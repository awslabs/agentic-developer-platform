"""The release preserves every historical gap as unresolved."""

import pytest
from sqlalchemy import create_engine, inspect, text

from tests.migrations.conftest_postgres import downgrade, upgrade


def test_resolution_migration_never_backfills_and_preserves_audit(pg_url):
    upgrade(pg_url, "195_managed_gitlab_sources")
    engine = create_engine(pg_url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO budget_accounting_gaps (request_id, scope_key, created_at) "
                "VALUES ('unknown', 'flow:tenant:flow', NOW()), ('audit', 'meter-key', NOW())"
            )
        )
    upgrade(pg_url, "196_accounting_gap_resolution")
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT count(*) FROM budget_accounting_gaps WHERE resolved_at IS NULL")) == 2
        conn.execute(
            text(
                "INSERT INTO budget_accounting_gaps (request_id, scope_key, created_at, resolved_at) "
                "VALUES ('settled', 'flow:tenant:flow', NOW(), NOW())"
            )
        )
    with pytest.raises(Exception, match="Resolved accounting history exists"):
        downgrade(pg_url, "195_managed_gitlab_sources")
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT count(*) FROM budget_accounting_gaps")) == 3
        conn.execute(text("DELETE FROM budget_accounting_gaps WHERE request_id = 'settled'"))
    downgrade(pg_url, "195_managed_gitlab_sources")
    with engine.connect() as conn:
        assert "resolved_at" not in {c["name"] for c in inspect(conn).get_columns("budget_accounting_gaps")}
        assert conn.scalar(text("SELECT count(*) FROM budget_accounting_gaps")) == 2
    engine.dispose()
