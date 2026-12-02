"""Either parent retains credential receipts and usage snapshots at one head."""

from datetime import UTC, datetime

import psycopg2
import pytest
from psycopg2 import sql
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.shared.models.organization import Organization
from src.shared.models.vault import UserCredential
from tests.migrations.conftest_postgres import run_alembic, upgrade
from tests.migrations.head_contract import GATEWAY_HEAD, HEAD_DOWNGRADE_REFUSAL

USAGE_TABLES = ("budget_settlement_receipts", "usage_export_snapshots", "usage_export_snapshot_lines")


@pytest.mark.parametrize("starting_revision", ["202_credential_receipt_labels", "201_usage_receipt_timestamp"])
@pytest.mark.parametrize("owner", ["team_id", "domain_app_id"])
def test_either_parent_preserves_both_histories_at_merged_head(pg_url, starting_revision, owner):
    upgrade(pg_url, starting_revision)

    def seed_credentials():
        engine = create_engine(pg_url)
        deleted_at = datetime(2026, 1, 1, tzinfo=UTC)
        metadata = {
            "org_id": "receipt-org",
            owner: "receipt-owner",
            "service": "github",
            "credential_type": "api_key",
            "label": "history",
            "secret_arn": "synthetic-secret-reference",
        }
        try:
            with Session(engine) as session:
                session.add(Organization(id="receipt-org", name="Receipt fixture"))
                session.commit()
                session.add(
                    UserCredential(
                        id="retained-receipt",
                        **metadata,
                        expires_at=deleted_at,
                        deletion_requested_at=deleted_at,
                        deletion_completed_at=deleted_at,
                    )
                )
                session.add(UserCredential(id="replacement", **metadata))
                session.commit()
        finally:
            engine.dispose()

    def seed_usage():
        with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO budget_settlement_receipts (org_id,request_id,user_id,cost_usd,total_tokens,allocation_key,created_at) "
                "VALUES ('receipt-org','settled-request','owner',0.01,6,%s,'2026-01-01T00:00:00Z')",
                ("c" * 64,),
            )
            cursor.execute(
                "INSERT INTO usage_export_snapshots (id,scope,high_watermark,expires_at) "
                "VALUES ('retained-snapshot','{\"tenant_id\":\"receipt-org\"}',1,'2027-01-01T00:00:00Z')"
            )
            cursor.execute(
                "INSERT INTO usage_export_snapshot_lines (snapshot_id,source_sequence,source_event_id,item) "
                "VALUES ('retained-snapshot',1,'settled-request',%s)",
                ('{"amount":"0.01","accounting_basis":"settled"}',),
            )

    def snapshot(tables, expected_revision):
        with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
            rows = {}
            for table in tables:
                cursor.execute(sql.SQL("SELECT to_jsonb(record) FROM {} AS record ORDER BY to_jsonb(record)::text").format(sql.Identifier(table)))
                rows[table] = cursor.fetchall()
                assert len(rows[table]) == (2 if table == "user_credentials" else 1)
            cursor.execute("SELECT version_num FROM alembic_version")
            assert cursor.fetchall() == [(expected_revision,)]
            return rows

    credential_parent = starting_revision == "202_credential_receipt_labels"
    existing_tables = ("user_credentials",) if credential_parent else USAGE_TABLES
    seed_existing = seed_credentials if credential_parent else seed_usage
    seed_incoming = seed_usage if credential_parent else seed_credentials
    seed_existing()
    before_upgrade = snapshot(existing_tables, starting_revision)
    upgrade(pg_url, "head")
    assert snapshot(existing_tables, GATEWAY_HEAD) == before_upgrade
    seed_incoming()
    all_tables = ("user_credentials",) + USAGE_TABLES
    before_rollback = snapshot(all_tables, GATEWAY_HEAD)
    refused = run_alembic(pg_url, "downgrade", "200_gitlab_security_documents")
    assert refused.returncode != 0
    assert any(message in refused.stderr for message in (HEAD_DOWNGRADE_REFUSAL, "Shared credential labels have been reused"))
    assert snapshot(all_tables, GATEWAY_HEAD) == before_rollback
    upgrade(pg_url, "head")
    assert snapshot(all_tables, GATEWAY_HEAD) == before_rollback
