"""Either released branch must converge without losing controller authority."""

import pytest
from sqlalchemy import create_engine, inspect, text

from alembic.script import ScriptDirectory
from src.shared.models.organization import Organization
from tests.migrations.conftest_postgres import GATEWAY_ROOT, upgrade
from tests.migrations.head_contract import GATEWAY_HEAD


def test_insights_and_supervisor_retain_their_published_parents():
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    assert scripts.get_heads() == [GATEWAY_HEAD]
    assert scripts.get_revision("209_merge_insights_supervisor").down_revision == ("208_insights_cell_controller", "208_flow_supervisor")
    for revision in ("208_insights_cell_controller", "208_flow_supervisor"):
        assert scripts.get_revision(revision).down_revision == "207_product_insights_policy"
    assert all(len(revision.revision) <= 32 for revision in scripts.walk_revisions())


@pytest.mark.parametrize("initial", ["207_product_insights_policy", "208_insights_cell_controller", "208_flow_supervisor"])
def test_postgres_upgrade_preserves_existing_cell_and_supervisor_defaults(pg_url, initial):
    upgrade(pg_url, initial)
    engine = create_engine(pg_url)
    controller = "controller-a" if initial == "208_insights_cell_controller" else None
    try:
        with engine.begin() as connection:
            connection.execute(Organization.__table__.insert().values(id="tenant", name="Migration tenant"))
            connection.execute(
                text("INSERT INTO projects (tenant_id, id, name, owner_user_id) VALUES ('tenant', 'project', 'Migration project', 'owner')")
            )
            connection.execute(
                text("""INSERT INTO connector_policy_realms
                (tenant_id, project_id, id, revision, descriptor_digest, descriptor, source_policy_ref, evidence_policy_ref)
                VALUES ('tenant', 'project', 'realm', 1, 'digest', '{}'::jsonb, 'source-policy', 'evidence-policy')""")
            )
            connection.execute(
                text("""INSERT INTO connector_cells
                (tenant_id, id, project_id, realm_id, realm_revision, database_ref, role_ref, object_prefix, workload_id, audience, routing_revision)
                VALUES ('tenant', 'cell', 'project', 'realm', 1, 'database', 'role', 'cells/cell/', 'collector-a', 'private', 7)""")
            )
            if controller:
                connection.execute(text("UPDATE connector_cells SET insights_controller_id = :controller"), {"controller": controller})
            if initial == "208_flow_supervisor":
                connection.execute(
                    text("UPDATE persona_platform_defaults SET updated_by = 'preserved-owner' WHERE persona_key = 'agent-task-flow-supervisor'")
                )
        upgrade(pg_url, "head")
        upgrade(pg_url, "head")
        with engine.connect() as connection:
            assert connection.scalars(text("SELECT version_num FROM alembic_version")).all() == [GATEWAY_HEAD]
            cell = connection.execute(
                text("SELECT workload_id, insights_controller_id, routing_revision, state FROM connector_cells WHERE id = 'cell'")
            ).one()
            assert cell == ("collector-a", controller, 7, "active")
            assert {"orchestration_supervisors", "orchestration_supervisor_checks", "orchestration_supervisor_guidance"} <= set(
                inspect(connection).get_table_names()
            )
            expected_owner = "preserved-owner" if initial == "208_flow_supervisor" else "migration:208_flow_supervisor"
            assert (
                connection.scalar(text("SELECT updated_by FROM persona_platform_defaults WHERE persona_key = 'agent-task-flow-supervisor'"))
                == expected_owner
            )
    finally:
        engine.dispose()
