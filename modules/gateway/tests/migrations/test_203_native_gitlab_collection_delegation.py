"""Real PostgreSQL keeps legacy delegation sources while adding native homes."""

import psycopg2
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.shared.models.organization import Organization
from tests.migrations.conftest_postgres import downgrade, run_alembic, upgrade
from tests.migrations.head_contract import GATEWAY_HEAD, HEAD_DOWNGRADE_REFUSAL


def insert_delegation(cursor, identifier, *, credential=None, installation=None, home=None, tenant="tenant"):
    columns = ",".join(
        [
            "id",
            "tenant_id",
            "credential_id",
            "installation_id",
            "service_id",
            "product_id",
            "project_id",
            "created_by",
            "operations",
            "sources",
            "capabilities",
            "visibility",
            "revision",
            "expires_at",
        ]
    )
    values = [identifier, tenant, credential, installation, "collector", "product", "project", "owner", "[]", "[]", "[]", "product", 1]
    if home is not None:
        columns = columns.replace(",expires_at", ",managed_gitlab_product_id,expires_at")
        values.append(home)
    cursor.execute(
        f"INSERT INTO credential_service_delegations ({columns}) VALUES ({','.join(['%s'] * len(values))},now() + interval '1 day')",
        values,
    )


@pytest.fixture
def legacy_delegations(pg_url):
    upgrade(pg_url, "202_credential_receipt_labels")
    engine = create_engine(pg_url)
    try:
        with Session(engine) as session:
            session.add_all([Organization(id="tenant", name="Fixture"), Organization(id="foreign-tenant", name="Other fixture")])
            session.commit()
    finally:
        engine.dispose()
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO products (tenant_id,id,name,purpose,intended_users,owner_user_id,starting_point,created_by)
            VALUES ('tenant','product','Fixture','Fixture','[]','owner','idea','owner')"""
        )
        cursor.execute("INSERT INTO projects (tenant_id,id,name,owner_user_id) VALUES ('tenant','project','Fixture','owner')")
        cursor.execute(
            """INSERT INTO product_project_bindings
            (tenant_id,id,product_id,project_id,relationship_revision,mapping_version,source_connection_id,provenance)
            VALUES ('tenant','relation','product','project',1,'profile-registry-1','adp.profile','{}')"""
        )
        cursor.execute(
            """INSERT INTO product_gitlab_homes (tenant_id,product_id,instance_url,group_id,full_path)
            VALUES ('tenant','product','https://gitlab.example.test',48,'tenant/product')"""
        )
        cursor.execute(
            """INSERT INTO user_credentials (id,org_id,service,credential_type,label,secret_arn,created_at)
            VALUES ('credential','tenant','jenkins','api_key','legacy','synthetic-reference',now())"""
        )
        cursor.execute(
            """INSERT INTO channel_tenant_map (id,provider,provider_scope_id,org_id,created_at)
            VALUES ('installation','github','fixed-scope','tenant',now())"""
        )
        insert_delegation(cursor, "legacy-credential", credential="credential")
        insert_delegation(cursor, "legacy-installation", installation="installation")
    return pg_url


def test_native_delegation_migration_preserves_legacy_constraints_and_rollback(legacy_delegations):
    pg_url = legacy_delegations
    upgrade(pg_url, "203_native_gitlab_delegation")
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute(
            """SELECT id,credential_id,installation_id,managed_gitlab_product_id
            FROM credential_service_delegations ORDER BY id"""
        )
        assert cursor.fetchall() == [
            ("legacy-credential", "credential", None, None),
            ("legacy-installation", None, "installation", None),
        ]
        insert_delegation(cursor, "native", home="product")

    for identifier, source, error in [
        ("neither", {}, psycopg2.errors.CheckViolation),
        ("both-credential", {"credential": "credential", "home": "product"}, psycopg2.errors.CheckViolation),
        ("both-installation", {"installation": "installation", "home": "product"}, psycopg2.errors.CheckViolation),
        ("wrong-home", {"home": "unknown"}, psycopg2.errors.ForeignKeyViolation),
        ("foreign-tenant", {"home": "product", "tenant": "foreign-tenant"}, psycopg2.errors.ForeignKeyViolation),
    ]:
        with pytest.raises(error):
            with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
                insert_delegation(cursor, identifier, **source)

    result = run_alembic(pg_url, "downgrade", "202_credential_receipt_labels")
    assert result.returncode != 0
    assert "refusing a rollback" in result.stderr
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchone() == ("203_native_gitlab_delegation",)
        cursor.execute("SELECT managed_gitlab_product_id FROM credential_service_delegations WHERE id='native'")
        assert cursor.fetchone() == ("product",)
        cursor.execute("DELETE FROM credential_service_delegations WHERE id='native'")

    downgrade(pg_url, "202_credential_receipt_labels")
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT id,credential_id,installation_id FROM credential_service_delegations ORDER BY id")
        assert cursor.fetchall() == [("legacy-credential", "credential", None), ("legacy-installation", None, "installation")]
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchone() == ("202_credential_receipt_labels",)
        cursor.execute(
            """SELECT count(*) FROM information_schema.columns
            WHERE table_name='credential_service_delegations' AND column_name='managed_gitlab_product_id'"""
        )
        assert cursor.fetchone() == (0,)
    for identifier, source in [("neither-after-rollback", {}), ("both-after-rollback", {"credential": "credential", "installation": "installation"})]:
        with pytest.raises(psycopg2.errors.CheckViolation):
            with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
                insert_delegation(cursor, identifier, **source)


@pytest.mark.parametrize("starting_revision", ["203_native_gitlab_delegation", "203_merge_credential_usage"])
def test_native_delegation_merge_preserves_both_parents_and_rollback_guards(legacy_delegations, starting_revision):
    pg_url = legacy_delegations
    upgrade(pg_url, starting_revision)
    if starting_revision == "203_native_gitlab_delegation":
        with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
            insert_delegation(cursor, "native", home="product")
    upgrade(pg_url, "head")
    if starting_revision == "203_merge_credential_usage":
        with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
            insert_delegation(cursor, "native", home="product")

    def snapshot():
        with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT version_num FROM alembic_version")
            assert cursor.fetchall() == [(GATEWAY_HEAD,)]
            cursor.execute("SELECT to_regclass('usage_export_snapshots'), to_regclass('usage_export_snapshot_lines')")
            assert cursor.fetchone() == ("usage_export_snapshots", "usage_export_snapshot_lines")
            cursor.execute("SELECT id,credential_id,installation_id,managed_gitlab_product_id FROM credential_service_delegations ORDER BY id")
            assert cursor.fetchall() == [
                ("legacy-credential", "credential", None, None),
                ("legacy-installation", None, "installation", None),
                ("native", None, None, "product"),
            ]

    snapshot()
    refused = run_alembic(pg_url, "downgrade", "202_credential_receipt_labels")
    assert refused.returncode != 0
    assert "refusing a rollback" in refused.stderr or HEAD_DOWNGRADE_REFUSAL in refused.stderr
    snapshot()
