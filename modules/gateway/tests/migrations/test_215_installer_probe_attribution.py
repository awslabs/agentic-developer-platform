"""Real PostgreSQL preserves human attribution and refuses destructive rollback."""

import pytest
from sqlalchemy import create_engine, text

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT


def test_installer_probe_attribution_preserves_existing_audit_and_refuses_loss(pg_url):
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    migration = scripts.get_revision("215_installer_probe_attribution")
    assert migration.down_revision == "214_devops_operational_reviews"
    engine = create_engine(pg_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE bedrock_destination_registry (id TEXT PRIMARY KEY, registered_by_user_id VARCHAR(255) NOT NULL)"))
            connection.execute(text("INSERT INTO bedrock_destination_registry VALUES ('existing', 'real-admin')"))
            with Operations.context(MigrationContext.configure(connection)):
                migration.module.upgrade()
            connection.execute(text("INSERT INTO bedrock_destination_registry VALUES ('installer', NULL)"))
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="attribution must survive"):
                migration.module.downgrade()
            assert connection.execute(text("SELECT id, registered_by_user_id FROM bedrock_destination_registry ORDER BY id")).all() == [
                ("existing", "real-admin"),
                ("installer", None),
            ]
            connection.execute(text("DELETE FROM bedrock_destination_registry WHERE id = 'installer'"))
            migration.module.downgrade()
            nullable = connection.scalar(
                text(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_name = 'bedrock_destination_registry' AND column_name = 'registered_by_user_id'"
                )
            )
            assert nullable == "NO"
            assert connection.scalar(text("SELECT registered_by_user_id FROM bedrock_destination_registry")) == "real-admin"
    finally:
        engine.dispose()
