"""Existing fixed leases stay fixed when the renewable-authorization schema arrives."""

import importlib.util
from pathlib import Path

from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, inspect, text

from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_lease_mode_migration_preserves_existing_fixed_timeouts(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "alembic/versions/211_dev_box_lease_mode.py"
    spec = importlib.util.spec_from_file_location("dev_box_lease_mode_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    metadata = MetaData()
    policies = Table(
        "dev_box_policies",
        metadata,
        Column("id", String(36), primary_key=True),
        Column("max_lease_minutes", Integer),
        Column("idle_stop_minutes", Integer),
    )
    boxes = Table("dev_boxes", metadata, Column("id", String(36), primary_key=True))
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(policies.insert().values(id="fixed-test", max_lease_minutes=17, idle_stop_minutes=7))
        connection.execute(boxes.insert().values(id="box"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        assert connection.execute(text("SELECT lease_mode, max_lease_minutes, idle_stop_minutes FROM dev_box_policies")).one() == ("fixed", 17, 7)
        assert connection.execute(text("SELECT lease_renewal FROM dev_boxes")).scalar() is None
        migration.downgrade()
        assert "lease_mode" not in {column["name"] for column in inspect(connection).get_columns("dev_box_policies")}
        assert "lease_renewal" not in {column["name"] for column in inspect(connection).get_columns("dev_boxes")}
    engine.dispose()
