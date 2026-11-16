"""Product automation intent survives rollback and a real PostgreSQL re-upgrade."""

from sqlalchemy import MetaData, Table, create_engine, select

from src.shared.models.organization import Organization
from tests.migrations.conftest_postgres import downgrade, upgrade


def test_automation_settings_survive_rollback_and_reupgrade(pg_url):
    upgrade(pg_url, "190_gitlab_automation")
    engine = create_engine(pg_url)
    try:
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
            connection.execute(projects.insert().values(tenant_id="tenant", id="base", name="Base project", owner_user_id="owner"))
            connection.execute(
                bindings.insert().values(
                    tenant_id="tenant",
                    id="binding",
                    product_id="product",
                    project_id="base",
                    relationship_revision=1,
                    mapping_version="profile-registry-1",
                    source_connection_id="adp.profile",
                    provenance={},
                )
            )
            connection.execute(
                automation.insert().values(
                    tenant_id="tenant",
                    product_id="product",
                    enabled=True,
                    default_project_id="base",
                    personas=["agent-codex-developer"],
                    revision=3,
                    status="ready",
                    updated_by="owner",
                    repositories=[{"project_id": 42, "path": "example/repository"}],
                )
            )
            before = dict(connection.execute(select(automation)).mappings().one())

        downgrade(pg_url, "189_haiku55_pricing")
        upgrade(pg_url, "190_gitlab_automation")

        with engine.connect() as connection:
            assert dict(connection.execute(select(automation)).mappings().one()) == before
    finally:
        engine.dispose()
