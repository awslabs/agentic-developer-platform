"""Exercise retained identities and uniqueness through the real migration chain."""

import psycopg2
import pytest
import sqlalchemy as sa

from src.orchestration.models import OrchestrationWorkClaim
from tests.migrations.conftest_postgres import run_alembic


def insert_claim(cursor, identifier, **scope):
    columns = ["id", "org_id", "provider_repository_id", "issue_number", "owner_kind", "owner_ref", "state", "generation", "claimed_at", "created_at"]
    values = [identifier, "fixture-tenant", 27, 9, "engine_flow", identifier, "held", 1, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"]
    columns.extend(scope)
    values.extend(scope.values())
    cursor.execute(f"INSERT INTO orchestration_work_claims ({','.join(columns)}) VALUES ({','.join(['%s'] * len(values))})", values)


def test_upgrade_preserves_old_claim_and_scopes_identical_provider_ids(pg_url):
    before = run_alembic(pg_url, "upgrade", "186_join_campaign_smart")
    assert before.returncode == 0, before.stderr[-4000:]
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        insert_claim(cursor, "original-github")
    after = run_alembic(pg_url, "upgrade", "head")
    assert after.returncode == 0, after.stderr[-4000:]
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT provider,provider_instance,owner_ref,generation FROM orchestration_work_claims WHERE id='original-github'")
        assert cursor.fetchone() == ("github", "https://github.com", "original-github", 1)
        insert_claim(cursor, "gitlab-one", provider="gitlab", provider_instance="https://gitlab.example.test")
        insert_claim(cursor, "gitlab-two", provider="gitlab", provider_instance="https://other.example.test")
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        with pytest.raises(psycopg2.errors.UniqueViolation):
            insert_claim(cursor, "duplicate-gitlab", provider="gitlab", provider_instance="https://gitlab.example.test")
        conn.rollback()
        with pytest.raises(psycopg2.errors.UniqueViolation):
            insert_claim(cursor, "duplicate-github")
        conn.rollback()
    engine = sa.create_engine(pg_url)
    try:
        columns = {item["name"]: item for item in sa.inspect(engine).get_columns("orchestration_work_claims")}
        assert set(columns) == set(OrchestrationWorkClaim.__table__.columns.keys())
        assert {name: value["nullable"] for name, value in columns.items()} == {
            column.name: column.nullable for column in OrchestrationWorkClaim.__table__.columns
        }
    finally:
        engine.dispose()
    downgrade = run_alembic(pg_url, "downgrade", "186_join_campaign_smart")
    assert downgrade.returncode != 0
    assert "GitLab delivery records require retention" in downgrade.stderr
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM orchestration_work_claims")
        assert cursor.fetchone()[0] == 3


def test_github_only_downgrade_preserves_original_claim(pg_url):
    result = run_alembic(pg_url, "upgrade", "head")
    assert result.returncode == 0, result.stderr[-4000:]
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        insert_claim(cursor, "retained-github")
    result = run_alembic(pg_url, "downgrade", "186_join_campaign_smart")
    assert result.returncode == 0, result.stderr[-4000:]
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT owner_ref,generation FROM orchestration_work_claims WHERE id='retained-github'")
        assert cursor.fetchone() == ("retained-github", 1)
