"""The registration and serving revisions share one lossless PostgreSQL chain."""

import uuid

import pytest
from sqlalchemy import text

from tests import test_installation_postgres as installation_fixtures

isolated_database = installation_fixtures.isolated_database
installation_postgres_url = installation_fixtures.installation_postgres_url
pytestmark = installation_fixtures.pytestmark


@pytest.mark.parametrize(
    "initial_head", ["059_bootstrap_progress", "060_existing_cluster_registration"]
)
async def test_upgrade_head_preserves_existing_rows_and_both_tables(
    isolated_database, initial_head
):
    from tests.test_organization_grant_migration import migrate

    _, engine, url, _, schema, _ = isolated_database
    initial = migrate(url, schema, "upgrade", initial_head)
    assert initial.returncode == 0, initial.stderr
    organization_id = uuid.uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            text("INSERT INTO organizations (id, name) VALUES (:id, 'preserved')"),
            {"id": organization_id},
        )

    for _attempt in range(2):
        result = migrate(url, schema, "upgrade", "head")
        assert result.returncode == 0, result.stderr

    async with engine.connect() as connection:
        assert (
            await connection.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "064_serving_result_delivery"
        assert (
            await connection.execute(
                text("SELECT name FROM organizations WHERE id=:id"),
                {"id": organization_id},
            )
        ).scalar_one() == "preserved"
        for table in (
            "cluster_registration_requests",
            "controller_serving_results",
            "controller_hybrid_activations",
        ):
            assert (
                await connection.execute(
                    text("SELECT to_regclass(:table)"), {"table": table}
                )
            ).scalar_one() == table


async def test_hybrid_command_revision_preserves_native_evidence_and_refuses_loss(
    isolated_database,
):
    from tests.test_organization_grant_migration import migrate

    _, engine, url, _, schema, _ = isolated_database
    initial = migrate(url, schema, "upgrade", "062_hybrid_activation_journal")
    assert initial.returncode == 0, initial.stderr
    insert = text("""INSERT INTO controller_node_commands
 (reference,operation_id,org_id,workspace_id,allocation_id,plan_digest,step_key,
 purpose,instance_id,region,account_id,contract,contract_sha256)
 VALUES (:reference,:operation,'org','workspace','allocation','digest','step',
 :purpose,'i-11111111111111111','us-east-1','123456789012','{}','digest')""")
    async with engine.begin() as connection:
        await connection.execute(
            insert,
            {"reference": "native", "operation": "native", "purpose": "node-bootstrap"},
        )
    result = migrate(url, schema, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    async with engine.begin() as connection:
        await connection.execute(
            insert,
            {
                "reference": "hybrid",
                "operation": "hybrid",
                "purpose": "hybrid-bootstrap",
            },
        )
        assert (
            await connection.execute(
                text(
                    "SELECT reference FROM controller_node_commands ORDER BY reference"
                )
            )
        ).scalars().all() == ["hybrid", "native"]
    refused = migrate(url, schema, "downgrade", "062_hybrid_activation_journal")
    assert refused.returncode != 0
    assert "hybrid command evidence must be preserved" in refused.stderr
    async with engine.connect() as connection:
        assert (
            await connection.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "064_serving_result_delivery"
