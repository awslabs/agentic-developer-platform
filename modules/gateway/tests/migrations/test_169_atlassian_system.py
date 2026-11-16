"""A shared Jira connection adds storage without changing existing credentials."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text

from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT, run_alembic, upgrade
from tests.migrations.head_contract import GATEWAY_HEAD, HEAD_DOWNGRADE_REFUSAL


def test_shared_jira_has_one_additive_head():
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    assert scripts.get_heads() == [GATEWAY_HEAD]
    assert scripts.get_revision("169_atlassian_system").down_revision == "168_merge_security_wa"


@pytest.mark.parametrize(
    "target_revision, refusal_message",
    [("169_atlassian_system", "Retain Jira Identity provider references"), ("head", HEAD_DOWNGRADE_REFUSAL)],
)
def test_additive_migration_retains_credentials_and_supports_provider_journal(pg_url, target_revision, refusal_message):
    upgrade(pg_url, "168_merge_security_wa")
    engine = create_engine(pg_url)
    try:
        with engine.begin() as connection:
            credentials = Table("user_credentials", MetaData(), autoload_with=connection)
            connection.execute(
                credentials.insert().values(
                    id="credential",
                    created_at=datetime.now(UTC),
                    org_id="tenant",
                    service="atlassian-mcp-system",
                    provider="agentcore-identity",
                    credential_type="api_key",
                    label="Shared Jira",
                    secret_arn="agentcore-identity:api-key:provider",
                )
            )
            before = dict(connection.execute(select(credentials)).mappings().one())
        upgrade(pg_url, target_revision)
        expected_revision = GATEWAY_HEAD if target_revision == "head" else target_revision
        with engine.begin() as connection:
            assert dict(connection.execute(select(credentials)).mappings().one()) == before
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == expected_revision
            # Reflect the selected historical schema rather than inserting newer ORM columns.
            binding = Table("atlassian_system_connections", MetaData(), autoload_with=connection)
            journal = Table("atlassian_system_keys", MetaData(), autoload_with=connection)
            connection.execute(
                binding.insert().values(
                    credential_id="credential",
                    org_id="tenant",
                    revision="revision",
                    site_id="site",
                    workload_name="workload",
                    provider_name="provider",
                    allowed_product_ids=["product"],
                    schemas={},
                    status="unverified",
                    created_by="admin",
                    created_at=datetime.now(UTC),
                )
            )
            connection.execute(
                journal.insert().values(
                    provider_name="provider",
                    org_id="tenant",
                    credential_id="credential",
                    created_at=datetime.now(UTC),
                )
            )
            assert connection.scalar(select(journal.c.provider_name)) == "provider"
            indexes = {item["name"] for item in inspect(connection).get_indexes("atlassian_system_connections")}
            assert "ix_atlassian_system_connections_org_id" in indexes
            binding_before = dict(connection.execute(select(binding)).mappings().one())
            journal_before = dict(connection.execute(select(journal)).mappings().one())

        refused = run_alembic(pg_url, "downgrade", "168_merge_security_wa")
        assert refused.returncode != 0
        assert refusal_message in refused.stderr
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == expected_revision
            assert dict(connection.execute(select(credentials)).mappings().one()) == before
            assert dict(connection.execute(select(binding)).mappings().one()) == binding_before
            assert dict(connection.execute(select(journal)).mappings().one()) == journal_before
    finally:
        engine.dispose()
