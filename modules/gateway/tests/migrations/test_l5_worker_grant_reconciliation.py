"""Real PostgreSQL regression checks for L5 grants after owner migrations."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from l5_services.migrations.worker_grants import reconcile_worker_grants
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from alembic.runtime.migration import MigrationContext
from tests.migrations.conftest_postgres import (
    _ensure_pgcrypto_shim,
    postgres_database,
    run_alembic,
    upgrade,
)

ROOT = Path(__file__).resolve().parents[4]
BOOTSTRAP = ROOT / "modules/L5-services/scripts/bootstrap-worker-db.sql"


@pytest.fixture(scope="module")
def grant_server(tmp_path_factory):
    # Roles are cluster-wide. Own a separate cluster rather than changing the
    # shared migration fixture's roles or using an ambient external server.
    pgserver = pytest.importorskip("pgserver")
    _ensure_pgcrypto_shim(pgserver)
    server = pgserver.get_server(str(tmp_path_factory.mktemp("l5-grant-cluster")))
    engine = create_engine(server.get_uri())
    with engine.begin() as connection:
        connection.execute(text("CREATE ROLE rds_iam"))
        connection.execute(text("CREATE ROLE unrelated_reader"))
        connection.execute(text("CREATE ROLE migration_owner"))
    engine.dispose()
    yield server
    server.cleanup()


@pytest.fixture
def grant_database(grant_server):
    with postgres_database(grant_server) as url:
        engine = create_engine(url)
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE product (id integer, secret text)"))
            connection.execute(text("GRANT SELECT (id) ON product TO unrelated_reader"))
            connection.execute(text("CREATE TABLE l5_existing (id integer)"))
            connection.execute(text("CREATE SEQUENCE l5_sequence"))
            connection.execute(text("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO unrelated_reader"))
        try:
            yield engine, url
        finally:
            with engine.begin() as connection:
                if connection.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='adp_l5_worker')")):
                    connection.execute(text("DROP OWNED BY adp_l5_worker"))
                    connection.execute(text("DROP ROLE adp_l5_worker"))
            engine.dispose()


def bootstrap(engine):
    # Use the real operator bootstrap; its BEGIN/COMMIT own this connection.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(BOOTSTRAP.read_text()))


def catalog(connection):
    return {
        "relations": connection.execute(
            text("""
            SELECT c.oid, c.relname, c.relkind, c.relowner, c.relacl::text,
                   (SELECT jsonb_agg(jsonb_build_array(attnum, attacl::text) ORDER BY attnum)
                    FROM pg_attribute WHERE attrelid=c.oid AND attacl IS NOT NULL)
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' ORDER BY c.oid
        """)
        ).all(),
        "defaults": connection.execute(text("SELECT oid,defaclacl::text FROM pg_default_acl ORDER BY oid")).all(),
        "schemas": connection.execute(text("SELECT oid,nspacl::text FROM pg_namespace ORDER BY oid")).all(),
        "database": connection.execute(text("SELECT datacl::text FROM pg_database WHERE datname=current_database()")).all(),
        "role": connection.execute(
            text("""
            SELECT rolname,rolsuper,rolinherit,rolcreatedb,rolcreaterole,
                   rolreplication,rolbypassrls,rolcanlogin
            FROM pg_roles WHERE rolname='adp_l5_worker'
        """)
        ).all(),
        "memberships": connection.execute(
            text("""
            SELECT roleid,member,grantor,admin_option FROM pg_auth_members
            WHERE member=(SELECT oid FROM pg_roles WHERE rolname='adp_l5_worker') ORDER BY roleid
        """)
        ).all(),
    }


def worker_rights(connection, table):
    return connection.execute(
        text("""
        SELECT a.privilege_type,a.is_grantable,a.grantor=c.relowner
        FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a
        WHERE c.oid=CAST(:table AS regclass)
          AND a.grantee=(SELECT oid FROM pg_roles WHERE rolname='adp_l5_worker')
        ORDER BY a.privilege_type
    """),
        {"table": table},
    ).all()


CRUD = [(name, False, True) for name in ["DELETE", "INSERT", "SELECT", "UPDATE"]]


def test_new_tables_get_only_missing_crud_and_repeated_run_is_unchanged(grant_database):
    engine, _ = grant_database
    bootstrap(engine)
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "l5_new""table" (id integer)'))
        connection.execute(text("CREATE TABLE l5_partitioned (id integer) PARTITION BY RANGE(id)"))
        connection.execute(text("CREATE TABLE l5_partial (id integer)"))
        connection.execute(text("GRANT SELECT ON l5_partial TO adp_l5_worker"))
        connection.execute(text("CREATE SCHEMA other"))
        connection.execute(text("CREATE TABLE other.l5_outside (id integer)"))
        connection.execute(text("CREATE VIEW l5_view AS SELECT id FROM l5_existing"))
        before = catalog(connection)
        reconcile_worker_grants(connection)
        after = catalog(connection)
        changed = {a[1] for b, a in zip(before["relations"], after["relations"], strict=True) if b != a}
        assert changed == {'l5_new"table', "l5_partitioned", "l5_partial"}
        assert {k: v for k, v in before.items() if k != "relations"} == {k: v for k, v in after.items() if k != "relations"}
        for table in ['"l5_new""table"', "l5_partitioned", "l5_partial"]:
            assert worker_rights(connection, table) == CRUD
        assert worker_rights(connection, "other.l5_outside") == []
        assert worker_rights(connection, "l5_view") == []
        reconcile_worker_grants(connection)
        assert catalog(connection) == after


def test_absent_worker_role_is_left_to_bootstrap(grant_database):
    engine, _ = grant_database
    with engine.begin() as connection:
        before = catalog(connection)
        reconcile_worker_grants(connection)
        assert catalog(connection) == before


@pytest.mark.parametrize(
    "unsafe_sql",
    [
        "ALTER ROLE adp_l5_worker SUPERUSER",
        "ALTER ROLE adp_l5_worker INHERIT",
        "ALTER ROLE adp_l5_worker CREATEDB",
        "ALTER ROLE adp_l5_worker CREATEROLE",
        "ALTER ROLE adp_l5_worker REPLICATION",
        "ALTER ROLE adp_l5_worker BYPASSRLS",
        "ALTER ROLE adp_l5_worker NOLOGIN",
        "GRANT unrelated_reader TO adp_l5_worker",
        "GRANT rds_iam TO adp_l5_worker WITH ADMIN OPTION",
        "REVOKE rds_iam FROM adp_l5_worker",
        "GRANT CREATE ON SCHEMA public TO adp_l5_worker",
        "GRANT SELECT ON product TO adp_l5_worker",
        "GRANT UPDATE (secret) ON product TO adp_l5_worker",
    ],
)
def test_unsafe_existing_scope_stops_before_any_grant(grant_database, unsafe_sql):
    engine, _ = grant_database
    bootstrap(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE l5_new (id integer)"))
        connection.execute(text(unsafe_sql))
        before = catalog(connection)
    with pytest.raises(DBAPIError, match="L5 worker grant reconciliation:"):
        with engine.begin() as connection:
            reconcile_worker_grants(connection)
    with engine.connect() as connection:
        assert catalog(connection) == before


def test_owner_transaction_rolls_back_ddl_and_grants_together(grant_database):
    engine, _ = grant_database
    bootstrap(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE l5_pending (id integer)"))
        before = catalog(connection)
    with pytest.raises(RuntimeError, match="migration failed"):
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE l5_new (id integer)"))
            reconcile_worker_grants(connection)
            assert worker_rights(connection, "l5_pending") == CRUD
            raise RuntimeError("migration failed")
    with engine.connect() as connection:
        assert catalog(connection) == before


def test_grant_failure_rolls_back_earlier_grants(grant_database):
    engine, _ = grant_database
    bootstrap(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE l5_a_owned (id integer)"))
        connection.execute(text("ALTER TABLE l5_a_owned OWNER TO migration_owner"))
        connection.execute(text("CREATE TABLE l5_z_foreign (id integer)"))
        connection.execute(text("ALTER TABLE l5_z_foreign OWNER TO unrelated_reader"))
        before = catalog(connection)
    with pytest.raises(DBAPIError, match="permission denied for table l5_z_foreign"):
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL ROLE migration_owner"))
            reconcile_worker_grants(connection)
    with engine.connect() as connection:
        assert catalog(connection) == before


def test_real_alembic_noop_upgrade_reconciles_existing_role(grant_database):
    engine, url = grant_database
    # The test's product table is deliberately minimal; full migrations own it.
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE product"))
    upgrade(url)
    bootstrap(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE l5_added_after_bootstrap (id integer)"))
        before = catalog(connection)
    upgrade(url)
    with engine.connect() as connection:
        assert worker_rights(connection, "l5_added_after_bootstrap") == CRUD
        after = catalog(connection)
        changed = {a[1] for b, a in zip(before["relations"], after["relations"], strict=True) if b != a}
        assert changed == {"l5_added_after_bootstrap"}
    upgrade(url)
    with engine.connect() as connection:
        assert catalog(connection) == after


def test_offline_postgresql_emits_executable_reconciliation(grant_database):
    output = io.StringIO()
    context = MigrationContext.configure(url="postgresql://", opts={"as_sql": True, "output_buffer": output})
    reconcile_worker_grants(context.bind)
    assert "DO $l5_worker_grants$" in output.getvalue()
    assert "ALTER DEFAULT PRIVILEGES" not in output.getvalue()
    engine, _ = grant_database
    bootstrap(engine)
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "l5_offline""quoted" (id integer)'))
        # Emitted SQL must be executable without a DBAPI percent-unescaping pass.
        with connection.connection.cursor() as cursor:
            cursor.execute(output.getvalue())
        assert worker_rights(connection, '"l5_offline""quoted"') == CRUD


def test_sqlite_migration_does_not_attempt_postgresql_grants(tmp_path):
    # Later existing revisions require PostgreSQL JSONB. Exercise the real sync
    # environment through the last initial SQLite-compatible revision.
    result = run_alembic(f"sqlite:///{tmp_path / 'migration.sqlite'}", "upgrade", "004_vault_schema")
    assert result.returncode == 0, result.stderr
