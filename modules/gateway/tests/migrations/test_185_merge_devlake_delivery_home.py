"""Upgrades from either deployed branch converge without rewriting history."""

import pytest
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text

from alembic.script import ScriptDirectory
from src.shared.models.organization import Organization
from tests.migrations.conftest_postgres import GATEWAY_ROOT, run_alembic, upgrade
from tests.migrations.head_contract import GATEWAY_HEAD, HEAD_DOWNGRADE_REFUSAL


def test_devlake_and_delivery_home_have_one_merge_head():
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    assert scripts.get_current_head() == GATEWAY_HEAD
    assert scripts.get_revision("185_merge_devlake_delivery_home").down_revision == ("184_devlake_job_completed_at", "182_product_delivery_home")
    assert scripts.get_revision("182_product_delivery_home").down_revision == "181_atlassian_forge"
    assert scripts.get_revision("182_devlake_completion_intents").down_revision == "181_atlassian_forge"


@pytest.mark.parametrize("initial", ["181_atlassian_forge", "182_product_delivery_home", "184_devlake_job_completed_at"])
@pytest.mark.parametrize("target_revision", ["185_merge_devlake_delivery_home", "head"])
def test_postgres_upgrade_preserves_both_branches(pg_url, initial, target_revision):
    upgrade(pg_url, initial)
    engine = create_engine(pg_url)
    home = {"provider": "github", "repository": "example/product"} if initial == "182_product_delivery_home" else None
    try:
        with engine.begin() as connection:
            connection.execute(Organization.__table__.insert().values(id="tenant", name="Migration tenant"))
            products = Table("products", MetaData(), autoload_with=connection)
            values = dict(
                tenant_id="tenant",
                id="product",
                name="Preserved",
                purpose="Migration test",
                intended_users=[],
                owner_user_id="owner",
                starting_point="idea",
                created_by="owner",
            )
            if home is not None:
                values["delivery_home_repository"] = home
            connection.execute(products.insert().values(**values))
            connection.execute(
                text("INSERT INTO projects (tenant_id, id, name, owner_user_id) VALUES ('tenant', 'project', 'Migration project', 'owner')")
            )
            connection.execute(
                text(
                    "INSERT INTO product_project_bindings "
                    "(tenant_id, id, product_id, project_id, relationship_revision, mapping_version, source_connection_id, provenance) "
                    "VALUES ('tenant', 'binding', 'product', 'project', 1, 'profile-registry-1', 'adp.profile', '{}')"
                )
            )
            if initial == "184_devlake_job_completed_at":
                connection.execute(text("UPDATE orchestration_completion_cursor SET plan_id = 'preserved-plan' WHERE id = 1"))
        upgrade(pg_url, target_revision)
        expected_revision = GATEWAY_HEAD if target_revision == "head" else target_revision
        with engine.connect() as connection:
            assert connection.scalars(text("SELECT version_num FROM alembic_version")).all() == [expected_revision]
            products = Table("products", MetaData(), autoload_with=connection)
            product = connection.execute(select(products).where(products.c.id == "product")).mappings().one()
            assert product["name"] == "Preserved"
            assert product["delivery_home_repository"] == home
            assert "completed_at" in {column["name"] for column in inspect(connection).get_columns("product_operations")}
            assert inspect(connection).has_table("orchestration_completion_intents")
            cursor = connection.execute(text("SELECT id, plan_id FROM orchestration_completion_cursor")).one()
            assert cursor == (1, "preserved-plan" if initial == "184_devlake_job_completed_at" else None)
        rollback = run_alembic(pg_url, "downgrade", initial)
        if target_revision == "head":
            assert rollback.returncode != 0 and HEAD_DOWNGRADE_REFUSAL in rollback.stderr
            with engine.connect() as connection:
                assert connection.scalars(text("SELECT version_num FROM alembic_version")).all() == [expected_revision]
                assert connection.execute(select(products).where(products.c.id == "product")).mappings().one() == product
                assert connection.execute(text("SELECT id, plan_id FROM orchestration_completion_cursor")).one() == cursor
        else:
            assert rollback.returncode == 0, rollback.stderr
        upgrade(pg_url, target_revision)
        with engine.connect() as connection:
            assert connection.scalars(text("SELECT version_num FROM alembic_version")).all() == [expected_revision]
            assert connection.execute(select(products).where(products.c.id == "product")).mappings().one() == product
            assert connection.execute(text("SELECT id, plan_id FROM orchestration_completion_cursor")).one() == cursor
    finally:
        engine.dispose()
