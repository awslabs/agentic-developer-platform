"""Upgrade either service history without losing owned cleanup evidence."""

import pytest
from l5_services.models import Configuration, PublicationRetryReceipt, SetupIntent
from l5_services.models.base import Base as L5Base
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text

from alembic.config import Config
from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT, upgrade


def test_finops_and_transform_histories_join_without_rewriting_parents():
    config = Config(str(GATEWAY_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(GATEWAY_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["163_merge_connector_cost"]
    assert scripts.get_revision("157_merge_transform_inquiry").down_revision == ("156_merge_transform_retry", "156_l5_finops_inquiry")
    assert scripts.get_revision("156_merge_transform_retry").down_revision == ("155_merge_finops_transform", "155_l5_publication_retry")
    assert scripts.get_revision("155_merge_finops_transform").down_revision == ("154_l5_finops_ownership", "154_l5_transform_cleanup")
    for revision in ("154_l5_finops_ownership", "154_l5_transform_cleanup"):
        assert scripts.get_revision(revision).down_revision == "153_l5_publications"
    assert all(len(revision.revision) <= 32 for revision in scripts.walk_revisions())


@pytest.mark.parametrize(
    "initial_revisions",
    [
        ("153_l5_publications",),
        ("154_l5_finops_ownership",),
        ("154_l5_transform_cleanup",),
        ("154_l5_finops_ownership", "154_l5_transform_cleanup"),
        ("155_merge_finops_transform",),
        ("155_l5_publication_retry",),
        ("155_merge_finops_transform", "155_l5_publication_retry"),
        ("156_merge_transform_retry",),
        ("156_l5_finops_inquiry",),
        ("156_merge_transform_retry", "156_l5_finops_inquiry"),
        ("157_merge_transform_inquiry",),
        ("161_merge_connector_finops",),
        ("157_merge_transform_inquiry", "161_merge_connector_finops"),
    ],
)
def test_upgrade_from_either_history_preserves_operations(pg_url, initial_revisions):
    for revision in initial_revisions:
        upgrade(pg_url, revision)
    engine = create_engine(pg_url)
    scope = {"tenant_id": "tenant-example", "product_id": "product-example", "project_id": "project-example"}
    try:
        with engine.begin() as connection:
            connection.execute(
                Configuration.__table__.insert().values(
                    **scope,
                    configuration_id="config-example",
                    service_id="transform",
                    relationship_revision="1",
                    owner_id="owner-example",
                    current_revision=1,
                    handoff_state="linked",
                )
            )
            connection.execute(
                SetupIntent.__table__.insert().values(
                    **scope,
                    operation_id="operation-example",
                    configuration_id="config-example",
                    service_id="transform",
                    actor_id="owner-example",
                    idempotency_key="setup-example-key",
                    scope=scope,
                    request={},
                    authorization={},
                    intent_hash="a" * 64,
                )
            )
            operations = Table("l5_service_binding_operations", MetaData(), autoload_with=connection)
            values = {
                "tenant_id": scope["tenant_id"],
                "operation_id": "operation-example",
                "action": "cleanup",
                "state": "succeeded",
                "revision": 2,
                "gaps": [],
                "attempts": 1,
                "reconcile_checks": 1,
                "creation_receipt": {"resource_id": "definition-example", "ownership": "owned"},
            }
            if "cleanup_receipt" in operations.c:
                values["cleanup_receipt"] = {"resource_id": "definition-example", "absent": True}
            connection.execute(operations.insert().values(**values))
            before = dict(connection.execute(select(operations)).mappings().one())
            retry_before = []
            if inspect(connection).has_table(PublicationRetryReceipt.__tablename__):
                connection.execute(
                    PublicationRetryReceipt.__table__.insert().values(
                        **scope,
                        service_id="devops",
                        actor_id="actor-example",
                        idempotency_key="retry-example-key",
                        publication_id="publication-example",
                        request_hash="b" * 64,
                        response={"publication_id": "publication-example", "state": "pending"},
                    )
                )
                retry_before = connection.execute(select(PublicationRetryReceipt)).mappings().all()
        upgrade(pg_url)
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "163_merge_connector_cost"
            operations = Table("l5_service_binding_operations", MetaData(), autoload_with=connection)
            after = dict(connection.execute(select(operations)).mappings().one())
            assert {key: after[key] for key in before} == before
            assert after["cleanup_receipt"] == before.get("cleanup_receipt")
            assert connection.execute(select(PublicationRetryReceipt)).mappings().all() == retry_before
            inspector = inspect(connection)
            assert set(L5Base.metadata.tables) <= set(inspector.get_table_names())
            for table in L5Base.metadata.sorted_tables:
                assert {column["name"] for column in inspector.get_columns(table.name)} == set(table.columns.keys())
    finally:
        engine.dispose()
