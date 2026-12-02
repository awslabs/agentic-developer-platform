"""Adding controller authority preserves cells and refuses a lossy rollback."""

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa

from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_additive_controller_migration_and_guarded_rollback():
    path = Path(__file__).resolve().parents[2] / "alembic/versions/208_insights_cell_controller.py"
    spec = importlib.util.spec_from_file_location("cell_controller_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE connector_cells (id TEXT PRIMARY KEY, workload_id TEXT NOT NULL)"))
        connection.execute(sa.text("INSERT INTO connector_cells VALUES ('cell-a', 'collector-a')"))
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        assert connection.execute(sa.text("SELECT workload_id, insights_controller_id FROM connector_cells")).one() == ("collector-a", None)
        connection.execute(sa.text("UPDATE connector_cells SET insights_controller_id = 'controller-a'"))
        with pytest.raises(RuntimeError, match="refusing to discard authority"):
            migration.downgrade()
        assert connection.execute(sa.text("SELECT insights_controller_id FROM connector_cells")).scalar() == "controller-a"
        connection.execute(sa.text("UPDATE connector_cells SET insights_controller_id = NULL"))
        migration.downgrade()
        assert connection.execute(sa.text("SELECT workload_id FROM connector_cells")).scalar() == "collector-a"
    engine.dispose()
