"""Upgrade existing execution storage and keep recovery metadata aligned."""

from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from l5_services import migrations
from l5_services.migrations.versions import (
    l5_admission_recovery, l5_bindings_and_setup, l5_configurations, l5_devops_resource_observation,
    l5_devops_space_intents, l5_events, l5_runs_and_work,
    l5_worker_attempts, l5_worker_evidence, l5_worker_fences, l5_worker_repair, l5_worker_runtime,
)
from l5_services.models.base import Base


def test_execution_migrations_have_one_upgrade_path():
    scripts = ScriptDirectory(str(Path(migrations.__file__).parent))
    assert scripts.get_current_head() == "l5_events_bindings_merge"
    revisions = [script.revision for script in scripts.walk_revisions()]
    assert revisions.index(l5_bindings_and_setup.revision) < revisions.index(l5_devops_resource_observation.revision)
    assert revisions.index(l5_bindings_and_setup.revision) < revisions.index(l5_devops_space_intents.revision)


def test_execution_recovery_upgrade_and_downgrade():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            l5_configurations.upgrade()
            l5_runs_and_work.upgrade()
            connection.execute(text("""
                INSERT INTO l5_service_runs
                (tenant_id, run_id, product_id, project_id, service_id, configuration_id,
                 configuration_revision, binding_id, trigger_id, binding_generation, revision,
                 input, admission, state, provider_state, deadline_at)
                VALUES ('tenant-a', 'run-a', 'product-a', 'project-a', 'security', 'config-a',
                        1, 'binding-a', 'manual-a', 1, 1, '{}', '{}', 'admitted', 'not_started',
                        '2026-01-01 01:00:00')
            """))
            l5_admission_recovery.upgrade()
            l5_worker_evidence.upgrade()
            l5_worker_runtime.upgrade()
            l5_worker_attempts.upgrade()
            l5_worker_repair.upgrade()
            l5_worker_fences.upgrade()
            l5_events.upgrade()
            l5_devops_space_intents.upgrade()
            l5_devops_resource_observation.upgrade()
            l5_bindings_and_setup.upgrade()
            inspector = inspect(connection)
            for table in Base.metadata.sorted_tables:
                columns = {column["name"] for column in inspector.get_columns(table.name)}
                assert columns == set(table.columns.keys())
                assert set(inspector.get_pk_constraint(table.name)["constrained_columns"]) == {
                    column.name for column in table.primary_key
                }
            row = connection.execute(text("SELECT run_id, no_effect_proof, retry_of FROM l5_service_runs")).one()
            assert tuple(row) == ("run-a", None, None)
            l5_bindings_and_setup.downgrade()
            l5_devops_resource_observation.downgrade()
            l5_devops_space_intents.downgrade()
            l5_events.downgrade()
            l5_worker_fences.downgrade()
            l5_worker_repair.downgrade()
            l5_worker_attempts.downgrade()
            l5_worker_runtime.downgrade()
            l5_worker_evidence.downgrade()
            l5_admission_recovery.downgrade()
            assert connection.scalar(text("SELECT run_id FROM l5_service_runs")) == "run-a"
            assert "l5_service_admission_preparations" not in inspect(connection).get_table_names()
            l5_runs_and_work.downgrade()
            l5_configurations.downgrade()
            assert inspect(connection).get_table_names() == []
    engine.dispose()


@pytest.mark.parametrize("initial_revision", [
    "l5_events", "l5_devops_space_intents", "l5_events_devops_merge", "l5_devops_resource_observation",
    "l5_bindings_and_setup", "l5_events_resource_merge",
])
def test_migration_graph_upgrades_from_either_branch_and_downgrades(initial_revision):
    scripts = ScriptDirectory(str(Path(migrations.__file__).parent))
    assert scripts.get_current_head() == "l5_events_bindings_merge"
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as connection:
            for target in (initial_revision, "head"):
                context = MigrationContext.configure(connection, opts={
                    "fn": lambda heads, context: scripts._upgrade_revs(target, heads),
                })
                with Operations.context(context):
                    context.run_migrations()
            assert context.get_current_heads() == ("l5_events_bindings_merge",)
            assert set(inspect(connection).get_table_names()) == {
                *Base.metadata.tables, "alembic_version",
            }
            for table in Base.metadata.sorted_tables:
                columns = {column["name"] for column in inspect(connection).get_columns(table.name)}
                assert columns == set(table.columns.keys())
            context = MigrationContext.configure(connection, opts={
                "fn": lambda heads, context: scripts._downgrade_revs("base", heads),
            })
            with Operations.context(context):
                context.run_migrations()
            assert context.get_current_heads() == ()
            assert inspect(connection).get_table_names() == ["alembic_version"]
    finally:
        engine.dispose()
