"""Exercise retained identities and uniqueness through the real migration chain."""

import psycopg2
import pytest
import sqlalchemy as sa

from src.orchestration.models import OrchestrationWorkClaim
from tests.migrations.conftest_postgres import run_alembic
from tests.migrations.head_contract import GATEWAY_HEAD, HEAD_DOWNGRADE_REFUSAL


def insert_claim(cursor, identifier, **scope):
    columns = ["id", "org_id", "provider_repository_id", "issue_number", "owner_kind", "owner_ref", "state", "generation", "claimed_at", "created_at"]
    values = [identifier, "fixture-tenant", 27, 9, "engine_flow", identifier, "held", 1, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"]
    columns.extend(scope)
    values.extend(scope.values())
    cursor.execute(f"INSERT INTO orchestration_work_claims ({','.join(columns)}) VALUES ({','.join(['%s'] * len(values))})", values)


@pytest.mark.parametrize(
    "target_revision, refusal_message",
    [("187_gitlab_flow_identity", "GitLab delivery records require retention"), ("head", HEAD_DOWNGRADE_REFUSAL)],
)
def test_upgrade_preserves_old_claim_and_scopes_identical_provider_ids(pg_url, target_revision, refusal_message):
    before = run_alembic(pg_url, "upgrade", "186_join_campaign_smart")
    assert before.returncode == 0, before.stderr[-4000:]
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        insert_claim(cursor, "original-github")
    after = run_alembic(pg_url, "upgrade", target_revision)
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
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT * FROM orchestration_work_claims ORDER BY id")
        retained = cursor.fetchall()
        assert len(retained) == 3
    downgrade = run_alembic(pg_url, "downgrade", "186_join_campaign_smart")
    assert downgrade.returncode != 0
    assert refusal_message in downgrade.stderr
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchone()[0] == (GATEWAY_HEAD if target_revision == "head" else target_revision)
        cursor.execute("SELECT * FROM orchestration_work_claims ORDER BY id")
        assert cursor.fetchall() == retained


def test_github_only_downgrade_preserves_original_claim(pg_url):
    result = run_alembic(pg_url, "upgrade", "187_gitlab_flow_identity")
    assert result.returncode == 0, result.stderr[-4000:]
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        insert_claim(cursor, "retained-github")
    result = run_alembic(pg_url, "downgrade", "186_join_campaign_smart")
    assert result.returncode == 0, result.stderr[-4000:]
    with psycopg2.connect(pg_url) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT version_num FROM alembic_version")
        assert cursor.fetchone()[0] == "186_join_campaign_smart"
        cursor.execute("SELECT owner_ref,generation FROM orchestration_work_claims WHERE id='retained-github'")
        assert cursor.fetchone() == ("retained-github", 1)
