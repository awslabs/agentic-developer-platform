"""Exercise backup-gated release migration against disposable PostgreSQL state."""

import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pgserver
import psycopg2
import pytest
from sqlalchemy.engine import make_url

from installation.config import Refusal
from installation.runner import Installer
from . import test_migration_backup


@pytest.fixture
def isolated_release_database(tmp_path):
    server = pgserver.get_server(tmp_path / "release-postgres")
    uri = server.get_uri()
    schema = "superplane"
    role = "release_migration"
    with psycopg2.connect(uri) as connection, connection.cursor() as cursor:
        cursor.execute(f'CREATE ROLE "{role}" LOGIN')
        cursor.execute(f'CREATE SCHEMA "{schema}" AUTHORIZATION "{role}"')
        cursor.execute(f'ALTER ROLE "{role}" SET search_path TO "{schema}"')
        for foreign in ("skypilot", "gateway"):
            cursor.execute(f'CREATE SCHEMA "{foreign}"')
            cursor.execute(f'CREATE TABLE "{foreign}".retained_state (value text)')
            cursor.execute(
                f'INSERT INTO "{foreign}".retained_state (value) VALUES (%s)',
                (foreign + "-existing",),
            )
    try:
        role_url = make_url(uri.replace("postgresql://", "postgresql+asyncpg://", 1))
        yield uri, role_url.set(username=role).render_as_string(hide_password=False)
    finally:
        server.cleanup()


def test_backup_gates_real_schema_upgrade_and_job_retry_preserves_data(
    isolated_release_database, tmp_path, environment, release, monkeypatch
):
    uri, role_url = isolated_release_database
    installer, instance, snapshot, calls = (
        test_migration_backup.backup_transport.__wrapped__(
            tmp_path, environment, release, monkeypatch
        )
    )
    installer.receipt["remote_lock"] = {"etag": "retained"}
    installer.verify_deployment_identity = lambda: None
    jobs = []
    waits = []
    api = Path(__file__).resolve().parents[2] / "src/superplane-api"
    migration_environment = dict(
        os.environ,
        DATABASE_URL=role_url,
        SUPERPLANE_DB_SCHEMA="superplane",
        SUPERPLANE_DATABASE_ALLOW_UNVERIFIED_LOCAL_TLS="true",
    )

    def apply(documents):
        assert len(documents) == 1 and not jobs
        jobs.extend(documents)
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=api,
            env=migration_environment,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    def wait(job):
        assert job["metadata"]["name"] == jobs[0]["metadata"]["name"]
        waits.append(job["metadata"]["name"])
        if len(waits) == 1:
            raise Refusal("Job result unavailable after database commit")

    installer.existing = lambda job: jobs[0] if jobs else None
    installer.apply = apply
    installer.wait_job = wait
    snapshot["Status"] = "creating"
    with pytest.raises(Refusal, match="Restorable backup does not match"):
        installer.migrate()
    assert not jobs
    with psycopg2.connect(uri) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('superplane.alembic_version')")
        assert cursor.fetchone() == (None,)

    snapshot["Status"] = "available"
    with pytest.raises(Refusal, match="Job result unavailable"):
        installer.phase("migration", installer.migrate)
    assert installer.receipt["status"] == "failed"
    assert "migration" not in installer.receipt
    assert len(jobs) == len(waits) == 1
    organization_id = uuid.uuid4()
    with (
        psycopg2.connect(uri, user="release_migration") as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "INSERT INTO organizations (id, name) VALUES (%s, %s)",
            (str(organization_id), "retained-org"),
        )

    reopened_dir = tmp_path / "reopened"
    reopened_dir.mkdir()
    reopened = Installer(environment, release, reopened_dir)
    reopened.resume(json.loads(installer.receipt_path.read_text()))
    reopened.aws = installer.aws
    reopened.verify_deployment_identity = lambda: None
    reopened.existing = installer.existing
    reopened.apply = lambda documents: pytest.fail("immutable migration Job reapplied")
    reopened.wait_job = wait
    reopened.phase("migration", reopened.migrate)
    assert reopened.run_id == installer.run_id
    assert reopened.receipt["completed"] == ["migration"]
    assert reopened.receipt["migration"]["job"] == jobs[0]["metadata"]["name"]
    assert (
        reopened.receipt["migration"]["schema"] == release["schema"]["observed"]["head"]
    )
    assert reopened.receipt["migration"]["image"].endswith(
        release["images"]["superplane-api"]
    )
    assert len(jobs) == 1 and len(waits) == 2
    assert [call[1] for call in calls] == [
        "describe-db-instances",
        "describe-db-snapshots",
        "describe-db-instances",
        "describe-db-snapshots",
        "describe-db-instances",
        "describe-db-snapshots",
    ]
    assert (
        reopened.receipt["backup_evidence"]["source_resource_id"]
        == instance["DbiResourceId"]
    )
    with psycopg2.connect(uri) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT version_num FROM superplane.alembic_version")
        assert cursor.fetchone() == (release["schema"]["observed"]["head"],)
        cursor.execute(
            "SELECT name FROM superplane.organizations WHERE id = %s",
            (str(organization_id),),
        )
        assert cursor.fetchone() == ("retained-org",)
        for foreign in ("skypilot", "gateway"):
            cursor.execute(f'SELECT value FROM "{foreign}".retained_state')
            assert cursor.fetchone() == (foreign + "-existing",)
            cursor.execute("SELECT to_regclass(%s)", (foreign + ".alembic_version",))
            assert cursor.fetchone() == (None,)
    for foreign in ("skypilot", "gateway"):
        with (
            psycopg2.connect(uri, user="release_migration") as connection,
            connection.cursor() as cursor,
        ):
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute(f'SELECT value FROM "{foreign}".retained_state')
