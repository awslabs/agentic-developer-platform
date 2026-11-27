"""Both deployed schema branches and fresh databases reach one complete head."""

import pytest
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text

from alembic.script import ScriptDirectory
from src.shared.models.organization import Organization
from tests.migrations.conftest_postgres import GATEWAY_ROOT, upgrade
from tests.migrations.head_contract import GATEWAY_HEAD

GITLAB_HEAD = "205_gitlab_credential_prepare"
SUPERVISOR_HEAD = "209_merge_insights_supervisor"
MERGE_REVISION = "210_merge_gitlab_supervisor"


def test_join_keeps_both_published_migration_histories():
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    assert scripts.get_heads() == [GATEWAY_HEAD]
    assert scripts.get_revision(MERGE_REVISION).down_revision == (GITLAB_HEAD, SUPERVISOR_HEAD)
    assert scripts.get_revision(GITLAB_HEAD).down_revision == "204_merge_native_collection"
    assert scripts.get_revision(SUPERVISOR_HEAD).down_revision == ("208_insights_cell_controller", "208_flow_supervisor")
    for initial, missing in ((GITLAB_HEAD, SUPERVISOR_HEAD), (SUPERVISOR_HEAD, GITLAB_HEAD)):
        pending = {revision.revision for revision in scripts.iterate_revisions("head", initial, implicit_base=True)}
        assert {MERGE_REVISION, missing} <= pending
        assert initial not in pending
    assert all(len(revision.revision) <= 32 for revision in scripts.walk_revisions())


@pytest.mark.parametrize("initial", [None, GITLAB_HEAD, SUPERVISOR_HEAD], ids=["fresh", "gitlab", "supervisor"])
def test_postgres_upgrade_preserves_prepared_credentials_and_supervisor_owner(pg_url, initial):
    if initial:
        upgrade(pg_url, initial)
    engine = create_engine(pg_url)
    try:
        before = None
        if initial:
            with engine.begin() as connection:
                metadata = MetaData()
                products = Table("products", metadata, autoload_with=connection)
                projects = Table("projects", metadata, autoload_with=connection)
                bindings = Table("product_project_bindings", metadata, autoload_with=connection)
                automation = Table("product_gitlab_automation", metadata, autoload_with=connection)
                connection.execute(Organization.__table__.insert().values(id="tenant", name="Migration tenant"))
                connection.execute(
                    products.insert().values(
                        tenant_id="tenant",
                        id="product",
                        name="Preserved",
                        purpose="Migration test",
                        intended_users=[],
                        owner_user_id="owner",
                        starting_point="idea",
                        created_by="owner",
                    )
                )
                connection.execute(projects.insert().values(tenant_id="tenant", id="project", name="Base project", owner_user_id="owner"))
                connection.execute(
                    bindings.insert().values(
                        tenant_id="tenant",
                        id="binding",
                        product_id="product",
                        project_id="project",
                        relationship_revision=1,
                        mapping_version="profile-registry-1",
                        source_connection_id="adp.profile",
                        provenance={},
                    )
                )
                values = dict(
                    tenant_id="tenant",
                    product_id="product",
                    enabled=initial == SUPERVISOR_HEAD,
                    default_project_id="project",
                    personas=["agent-codex-developer"],
                    revision=3,
                    status="ready" if initial == SUPERVISOR_HEAD else "preparing",
                    updated_by="owner",
                    repositories=[{"project_id": 42, "path": "example/repository"}],
                )
                if initial == GITLAB_HEAD:
                    values["credential_preparation_project_id"] = 42
                connection.execute(automation.insert().values(**values))
                before = dict(connection.execute(select(automation)).mappings().one())
                if initial == SUPERVISOR_HEAD:
                    connection.execute(
                        text("UPDATE persona_platform_defaults SET updated_by = 'preserved-owner' WHERE persona_key = 'agent-task-flow-supervisor'")
                    )

        upgrade(pg_url, "head")
        upgrade(pg_url, "head")
        with engine.connect() as connection:
            assert connection.scalars(text("SELECT version_num FROM alembic_version")).all() == [GATEWAY_HEAD]
            schema = inspect(connection)
            assert {"orchestration_supervisors", "orchestration_supervisor_checks", "orchestration_supervisor_guidance"} <= set(
                schema.get_table_names()
            )
            assert "insights_controller_id" in {column["name"] for column in schema.get_columns("connector_cells")}
            assert "credential_preparation_project_id" in {column["name"] for column in schema.get_columns("product_gitlab_automation")}
            assert "ck_gitlab_credential_preparation_inert" in {
                constraint["name"] for constraint in schema.get_check_constraints("product_gitlab_automation")
            }
            owner = connection.scalar(text("SELECT updated_by FROM persona_platform_defaults WHERE persona_key = 'agent-task-flow-supervisor'"))
            assert owner == ("preserved-owner" if initial == SUPERVISOR_HEAD else "migration:208_flow_supervisor")
            automation = Table("product_gitlab_automation", MetaData(), autoload_with=connection)
            if before:
                expected = {**before, "credential_preparation_project_id": 42 if initial == GITLAB_HEAD else None}
                assert dict(connection.execute(select(automation)).mappings().one()) == expected
            else:
                assert connection.execute(select(automation)).first() is None
    finally:
        engine.dispose()
