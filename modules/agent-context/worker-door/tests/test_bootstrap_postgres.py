"""Use a disposable real PostgreSQL server to prove first-install and retry DDL."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid

import psycopg2
import pytest

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("door_bootstrap", ROOT / "modules/agent-context/door/bootstrap.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


@pytest.fixture(scope="module")
def postgres():
    if not shutil.which("docker"):
        pytest.skip("Docker is required for the isolated real PostgreSQL acceptance")
    name = "adp-worker-door-test-" + uuid.uuid4().hex[:10]
    subprocess.run(["docker", "run", "--rm", "-d", "--name", name, "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
                    "-p", "127.0.0.1::5432", "postgres:16-alpine"], check=True, capture_output=True, timeout=90)
    try:
        port = subprocess.check_output(["docker", "inspect", "--format", '{{(index (index .NetworkSettings.Ports "5432/tcp") 0).HostPort}}', name], text=True).strip()
        connection = None
        for _ in range(60):
            try:
                connection = psycopg2.connect(host="127.0.0.1", port=port, user="postgres", dbname="postgres", connect_timeout=1)
                break
            except psycopg2.OperationalError:
                time.sleep(0.5)
        assert connection is not None, "Fixture PostgreSQL did not become ready"
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute("CREATE ROLE rds_iam")
            cursor.execute("CREATE ROLE fixture_master LOGIN CREATEDB CREATEROLE")
            cursor.execute("GRANT rds_iam TO fixture_master WITH ADMIN OPTION")
        yield connection, port
        connection.close()
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True, timeout=30)


def master(port):
    return psycopg2.connect(host="127.0.0.1", port=port, user="fixture_master", dbname="postgres")


def test_non_superuser_bootstrap_retries_and_complete_alembic_schema(postgres):
    admin, port = postgres
    connection = master(port)
    try:
        for _ in range(2):
            module.bootstrap(connection, database="door_fixture", role="door_fixture_svc", owner="adp:fixture:door")
    finally:
        connection.close()
    env = {**os.environ, "AC_DATABASE_URL": f"postgresql+asyncpg://door_fixture_svc@127.0.0.1:{port}/door_fixture",
           "AC_RDS_IAM_AUTH": "false"}
    result = subprocess.run(["alembic", "upgrade", "head"], cwd=ROOT / "modules/agent-context/alembic",
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    database = psycopg2.connect(host="127.0.0.1", port=port, user="door_fixture_svc", dbname="door_fixture")
    with database.cursor() as cursor:
        cursor.execute("SELECT tenant_id, owner_sub, allowed_principals FROM repositories LIMIT 0")
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchone()[0] == "020_product_context_config"
    database.close()


def test_foreign_role_refuses_without_changing_its_comment(postgres):
    admin, port = postgres
    with admin.cursor() as cursor:
        cursor.execute("CREATE ROLE foreign_door LOGIN")
    connection = master(port)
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
    admin, port = postgres
    with admin.cursor() as cursor:
        cursor.execute("CREATE DATABASE existing_foreign")
    connection = master(port)
    try:
        with pytest.raises(ValueError, match="database belongs"):
            module.bootstrap(connection, database="existing_foreign", role="isolated_door", owner="adp:fixture:isolated")
    finally:
        connection.close()
    with admin.cursor() as cursor:
        cursor.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='existing_foreign'")
        assert cursor.fetchone()[0] == "postgres"
