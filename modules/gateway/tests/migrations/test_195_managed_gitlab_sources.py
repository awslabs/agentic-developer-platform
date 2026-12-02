"""Real PostgreSQL preserves existing sources and constrains native-home references."""

import psycopg2
import pytest
from sqlalchemy import MetaData, Table, create_engine
from sqlalchemy.orm import Session

from src.shared.models.base import utcnow
from src.shared.models.organization import Organization
from tests.migrations.conftest_postgres import downgrade, upgrade


def test_managed_home_source_migration_and_constraints(pg_url):
    upgrade(pg_url, "194_gpt61_sol_terra_pricing")
    engine = create_engine(pg_url)
    with Session(engine) as db:
        db.add(Organization(id="tenant", name="Example"))
        db.flush()
        credentials = Table("user_credentials", MetaData(), autoload_with=db.connection())
        db.execute(
            credentials.insert().values(
                id="credential",
                org_id="tenant",
                service="gitlab",
                credential_type="api_key",
                label="Existing",
                secret_arn="fixture",
                created_at=utcnow(),
            )
        )
        db.commit()
    engine.dispose()
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("""INSERT INTO products (tenant_id,id,name,purpose,intended_users,owner_user_id,starting_point,created_by)
            VALUES ('tenant','product','Example','Example','[]','owner','idea','owner')""")
        cursor.execute("""INSERT INTO projects (tenant_id,id,name,owner_user_id)
            VALUES ('tenant','project','Example','owner')""")
        cursor.execute("""INSERT INTO product_project_bindings
            (tenant_id,id,product_id,project_id,relationship_revision,mapping_version,source_connection_id,provenance)
            VALUES ('tenant','relation','product','project',1,'profile-registry-1','adp.profile','{}')""")
        cursor.execute("""INSERT INTO product_gitlab_homes (tenant_id,product_id,instance_url,group_id,full_path)
            VALUES ('tenant','product','https://gitlab.example.test',48,'tenant/product')""")
        cursor.execute("""INSERT INTO product_source_bindings
            (tenant_id,id,project_id,kind,provider,credential_id,namespace,native_id,desired)
            VALUES ('tenant','legacy','project','repository','gitlab','credential','48','5','{}')""")
    upgrade(pg_url, "195_managed_gitlab_sources")
    # Empty-new-feature rollback is safe and does not rewrite existing selections.
    downgrade(pg_url, "194_gpt61_sol_terra_pricing")
    upgrade(pg_url, "195_managed_gitlab_sources")
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT credential_id,managed_gitlab_product_id FROM product_source_bindings WHERE id='legacy'")
        assert cursor.fetchone() == ("credential", None)
        cursor.execute("""INSERT INTO product_source_bindings
            (tenant_id,id,project_id,kind,provider,managed_gitlab_product_id,namespace,native_id,desired)
            VALUES ('tenant','managed','project','repository','gitlab','product','48','6','{}')""")
    for home, credential, provider, error in [
        ("product", "credential", "gitlab", psycopg2.errors.CheckViolation),
        (None, None, "gitlab", psycopg2.errors.CheckViolation),
        ("product", None, "github", psycopg2.errors.CheckViolation),
        ("foreign-product", None, "gitlab", psycopg2.errors.ForeignKeyViolation),
    ]:
        with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
            with pytest.raises(error):
                cursor.execute(
                    """INSERT INTO product_source_bindings
                    (tenant_id,id,project_id,kind,provider,managed_gitlab_product_id,credential_id,namespace,native_id,desired)
                    VALUES ('tenant','invalid','project','repository',%s,%s,%s,'48','7','{}')""",
                    (provider, home, credential),
                )
    # A rollback must never erase managed bindings or their audit history.
    with pytest.raises(AssertionError, match="refusing a rollback"):
        downgrade(pg_url, "194_gpt61_sol_terra_pricing")
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT managed_gitlab_product_id FROM product_source_bindings WHERE id='managed'")
        assert cursor.fetchone() == ("product",)
