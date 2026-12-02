"""Actual review DDL preserves native ownership before any downgrade drops."""

from datetime import UTC, datetime

import pytest
from l5_services.models import Binding, Configuration, ConfigurationVersion, Run
from l5_services.models.devops_operational_review import DevopsOperationalReview, DevopsOperationalReviewRun
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.dialects.postgresql import JSONB

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT, downgrade, run_alembic, upgrade
from tests.migrations.l5_schema import upgrade_l5_gateway_schema

REVISION = "214_devops_operational_reviews"
PARENT = "213_gitlab_native_credentials"
REFUSAL = "Native operational review ownership and execution history must survive rollback; keep both journals"
MODELS = (DevopsOperationalReview, DevopsOperationalReviewRun)


@pytest.mark.parametrize("database", ["sqlite", "postgresql"])
def test_review_migration_reverses_empty_schema_but_retains_definitions_and_completed_runs(request, database):
    url = request.getfixturevalue("pg_url") if database == "postgresql" else "sqlite:///:memory:"
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    bridge = scripts.get_revision(REVISION)
    assert bridge.down_revision == PARENT and len(REVISION) <= 32
    if database == "postgresql":
        upgrade(url, PARENT)
    engine = create_engine(url)
    now = datetime(2026, 11, 29, tzinfo=UTC)
    scope = {"tenant_id": "review-tenant", "product_id": "review-product", "project_id": "review-project"}

    def migrate(direction):
        if database == "postgresql":
            (upgrade if direction == "upgrade" else downgrade)(url, REVISION if direction == "upgrade" else PARENT)
        else:
            with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                getattr(bridge.module, direction)()

    def refuse_and_preserve(models):
        with engine.connect() as connection:
            before = {model: connection.execute(select(model)).mappings().all() for model in models}
        if database == "postgresql":
            refused = run_alembic(url, "downgrade", PARENT)
            assert refused.returncode != 0 and REFUSAL in refused.stderr
        else:
            with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                with pytest.raises(RuntimeError, match=REFUSAL):
                    bridge.module.downgrade()
        with engine.connect() as connection:
            assert all(inspect(connection).has_table(model.__tablename__) for model in MODELS)
            for model, rows in before.items():
                assert connection.execute(select(model)).mappings().all() == rows
            if database == "postgresql":
                assert connection.scalar(text("SELECT version_num FROM alembic_version")) == REVISION

    try:
        with engine.begin() as connection:
            if database == "sqlite":
                connection.execute(text("PRAGMA foreign_keys=ON"))
                upgrade_l5_gateway_schema(connection, through_revision="205_l5_setup_autofill")
            assert not any(inspect(connection).has_table(model.__tablename__) for model in MODELS)
            connection.execute(
                Configuration.__table__.insert().values(
                    **scope,
                    configuration_id="review-config",
                    service_id="devops",
                    relationship_revision="1",
                    owner_id="review-owner",
                    current_revision=1,
                    handoff_state="linked",
                )
            )
            connection.execute(
                ConfigurationVersion.__table__.insert().values(
                    tenant_id=scope["tenant_id"],
                    configuration_id="review-config",
                    revision=1,
                    settings={},
                    inherited_fields=[],
                    gaps=[],
                    state="ready",
                    hash="a" * 64,
                )
            )
            connection.execute(
                Binding.__table__.insert().values(
                    **scope,
                    binding_id="review-binding",
                    configuration_id="review-config",
                    service_id="devops",
                    scope=scope,
                    revision=1,
                    generation=1,
                    state="ready",
                    ownership="adp_created",
                    connection_ref={"retained": True},
                    connection_key="review-connection",
                    native_resource_ref={"record_id": "review-space"},
                    readiness=[],
                    gaps=[],
                )
            )
            connection.execute(
                Run.__table__.insert().values(
                    **scope,
                    run_id="review-run",
                    service_id="devops",
                    configuration_id="review-config",
                    configuration_revision=1,
                    binding_id="review-binding",
                    trigger_id="operational-review:review-definition",
                    binding_generation=1,
                    input={"capability": "prevention"},
                    deadline_at=now,
                    state="succeeded",
                )
            )
            original = {model: connection.execute(select(model)).mappings().all() for model in (Configuration, ConfigurationVersion, Binding, Run)}

        migrate("upgrade")
        with engine.connect() as connection:
            inspector = inspect(connection)
            for model in MODELS:
                table = model.__table__
                assert {column["name"] for column in inspector.get_columns(table.name)} == set(table.columns.keys())
                assert set(inspector.get_pk_constraint(table.name)["constrained_columns"]) == set(table.primary_key.columns.keys())
                assert len(inspector.get_foreign_keys(table.name)) == len(table.foreign_key_constraints)
                assert connection.execute(select(model)).all() == []
            if database == "postgresql":
                assert isinstance(
                    next(column for column in inspector.get_columns(MODELS[0].__tablename__) if column["name"] == "definition")["type"], JSONB
                )
        migrate("downgrade")
        with engine.connect() as connection:
            assert not any(inspect(connection).has_table(model.__tablename__) for model in MODELS)
            for model, rows in original.items():
                assert connection.execute(select(model)).mappings().all() == rows

        migrate("upgrade")
        with engine.begin() as connection:
            connection.execute(
                DevopsOperationalReview.__table__.insert().values(
                    **scope,
                    review_id="review-definition",
                    binding_id="review-binding",
                    configuration_revision=1,
                    binding_generation=1,
                    name="availability",
                    definition={"policy_markdown": "AV-1: desiredCount >= 2"},
                    definition_hash="b" * 64,
                    prompt="read-only policy review",
                    native_space_id="review-space",
                    native_asset_ref=None,
                    state="outcome_unknown",
                    last_error={"code": "accepted_response_lost"},
                    created_at=now,
                )
            )
        # An unknown CreateAsset outcome owns recovery even before its asset ID
        # is known. Refusal must leave the still-empty run table intact too.
        refuse_and_preserve((*original, *MODELS))
        with engine.begin() as connection:
            connection.execute(
                DevopsOperationalReview.__table__.update().values(
                    native_asset_ref={"asset_id": "original-asset", "version": 1}, state="ready", last_error=None
                )
            )
            connection.execute(
                DevopsOperationalReviewRun.__table__.insert().values(
                    tenant_id=scope["tenant_id"],
                    run_id="review-run",
                    review_id="review-definition",
                    request_hash="c" * 64,
                    request={"mode": "once", "max_cost": "5"},
                    scheduled_at=now,
                    native_trigger_id="original-trigger",
                    native_task_id="original-task",
                    native_execution_id="original-execution",
                    state="completed",
                    cleanup_state="paused",
                    result_id="retained-result",
                )
            )
        # Successful cleanup does not make the original task/report ownership
        # disposable. Both journals and unrelated execution rows must survive.
        refuse_and_preserve((*original, *MODELS))
    finally:
        engine.dispose()
