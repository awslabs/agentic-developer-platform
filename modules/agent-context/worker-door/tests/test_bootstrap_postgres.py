"""Mandatory real PG16 DDL on ARC's daemonless runner.

pgserver omits pgcrypto. Reuse the gateway fixture's exact test-only extension
shim for its one redundant CREATE EXTENSION statement; actual UUID generation
uses PostgreSQL16 core. This does NOT verify real pgcrypto installation. The
canonical migrations and non-superuser bootstrap are otherwise unmodified.
"""
import ast
import importlib.util
import os
from pathlib import Path
import re
import subprocess

import pgserver
import psycopg2
import pytest
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("door_bootstrap", ROOT / "modules/agent-context/door/bootstrap.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def ensure_only_redundant_pgcrypto_ddl():
    strings = [node.value for path in (ROOT / "modules/agent-context/alembic/versions").glob("*.py")
               for node in ast.walk(ast.parse(path.read_text())) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    assert [value for value in strings if re.search(r"\bpgcrypto\b", value, re.I)] == ["CREATE EXTENSION IF NOT EXISTS pgcrypto"]
    # Any future dependency on pgcrypto's own functions needs a real extension
    # fixture; core UUID defaults are the sole reason for this existing DDL.
    assert not any(re.search(r"\b(?:digest|hmac|crypt|gen_salt|encrypt\w*|decrypt\w*|gen_random_bytes|pgp_\w+)\s*\(", value, re.I)
                   for value in strings)


@pytest.fixture(scope="module")
def postgres(tmp_path_factory):
    ensure_only_redundant_pgcrypto_ddl()
    spec = importlib.util.spec_from_file_location("gateway_pg_fixture", ROOT / "modules/gateway/tests/migrations/conftest_postgres.py")
    gateway_fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gateway_fixture)
    try:
        gateway_fixture._ensure_pgcrypto_shim(pgserver)
    except pytest.skip.Exception as error:
        pytest.fail("Required PG16 fixture setup unavailable: " + str(error))
    data = tmp_path_factory.mktemp("worker-door-pg16")
    server = pgserver.get_server(data, cleanup_mode="delete")
    connection = None
    try:
        info = server.get_postmaster_info()
        assert info.socket_dir is not None, "Use the owned local Unix socket, never an external database"
        connection = psycopg2.connect(server.get_uri())
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('server_version_num')::int / 10000, pg_catalog.gen_random_uuid()")
            major, identifier = cursor.fetchone()
            assert major == 16 and identifier, "The real PostgreSQL16 native UUID function is required"
            cursor.execute("CREATE ROLE rds_iam")
            cursor.execute("CREATE ROLE fixture_master LOGIN CREATEDB CREATEROLE")
            cursor.execute("GRANT rds_iam TO fixture_master WITH ADMIN OPTION")
            cursor.execute("SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname='fixture_master'")
            assert cursor.fetchone() == (False, True, True)
        yield connection, info
    finally:
        if connection is not None:
            connection.close()
        server.cleanup()
        assert not data.exists(), "Owned PostgreSQL fixture data must be removed"


def master(info):
    return psycopg2.connect(info.get_uri(user="fixture_master", database="postgres"))


def test_non_superuser_bootstrap_retries_and_complete_alembic_schema(postgres):
    admin, info = postgres
    connection = master(info)
    try:
        for _ in range(2):
            module.bootstrap(connection, database="door_fixture", role="door_fixture_svc", owner="adp:fixture:door")
    finally:
        connection.close()
    # Preinstall only the maintained shim as the disposable server's admin.
    # CI cannot assert trusted-extension installation; production/Docker proof
    # is separate. Every remaining migration runs as the owned app role.
    extension = psycopg2.connect(info.get_uri(database="door_fixture"))
    try:
        extension.autocommit = True
        with extension.cursor() as cursor:
            cursor.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
    finally:
        extension.close()
    uri = info.get_uri(user="door_fixture_svc", database="door_fixture")
    env = {**os.environ, "AC_DATABASE_URL": uri.replace("postgresql://", "postgresql+asyncpg://", 1),
           "AC_RDS_IAM_AUTH": "false"}
    result = subprocess.run(["alembic", "upgrade", "head"], cwd=ROOT / "modules/agent-context/alembic",
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    database = psycopg2.connect(uri)
    with database.cursor() as cursor:
        cursor.execute("SELECT tenant_id, owner_sub, allowed_principals FROM repositories LIMIT 0")
        cursor.execute("SELECT staging_manifest FROM understanding_publications LIMIT 0")
        cursor.execute("SELECT publication_id, page_index, sha256, record_count, byte_count FROM understanding_publication_pages LIMIT 0")
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchone()[0] == ScriptDirectory(str(ROOT / "modules/agent-context/alembic")).get_current_head()
        cursor.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = 'ix_understanding_map_window'::regclass")
        assert cursor.fetchone() == (True,)
    database.close()


def test_foreign_role_refuses_without_changing_its_comment(postgres):
    admin, info = postgres
    with admin.cursor() as cursor:
        cursor.execute("CREATE ROLE foreign_door LOGIN")
    connection = master(info)
    try:
        with pytest.raises(ValueError, match="another installation"):
            module.bootstrap(connection, database="foreign_db", role="foreign_door", owner="adp:fixture:door")
    finally:
        connection.close()
    with admin.cursor() as cursor:
        cursor.execute("SELECT shobj_description(oid, 'pg_authid') FROM pg_roles WHERE rolname='foreign_door'")
        assert cursor.fetchone()[0] is None
        cursor.execute("SELECT 1 FROM pg_database WHERE datname='foreign_db'")
        assert cursor.fetchone() is None


def test_foreign_database_owner_refused(postgres):
    admin, info = postgres
    with admin.cursor() as cursor:
        cursor.execute("CREATE DATABASE existing_foreign")
    connection = master(info)
    try:
        with pytest.raises(ValueError, match="database belongs"):
            module.bootstrap(connection, database="existing_foreign", role="isolated_door", owner="adp:fixture:isolated")
    finally:
        connection.close()
    with admin.cursor() as cursor:
        cursor.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='existing_foreign'")
        assert cursor.fetchone()[0] == "postgres"
