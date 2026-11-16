"""The real Gateway upgrade installs and retains reviewed Continuum handoffs."""

from datetime import UTC, datetime

import pytest
from l5_services.models import AssessmentResult, Configuration, ConfigurationVersion, Run
from l5_services.models.result import ResultDetail
from l5_services.models.security_remediation import SecurityRemediation
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError

from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT, run_alembic, upgrade
from tests.migrations.head_contract import GATEWAY_HEAD, HEAD_DOWNGRADE_REFUSAL


def test_gateway_upgrade_installs_remediation_only_at_its_bridge_and_retains_receipts(pg_url):
    scripts = ScriptDirectory(str(GATEWAY_ROOT / "alembic"))
    bridge = scripts.get_revision("191_l5_security_remediation")
    assert bridge.down_revision == "190_gitlab_automation"
    assert scripts.get_heads() == [GATEWAY_HEAD]
    upgrade(pg_url, "190_gitlab_automation")
    engine = create_engine(pg_url)
    scope = {"tenant_id": "tenant-example", "product_id": "product-example", "project_id": "project-example"}
    now = datetime(2026, 11, 11, tzinfo=UTC)
    table = SecurityRemediation.__table__
    try:
        with engine.begin() as connection:
            assert not inspect(connection).has_table(table.name)
            connection.execute(
                Configuration.__table__.insert().values(
                    **scope,
                    configuration_id="config-example",
                    service_id="security",
                    relationship_revision="1",
                    owner_id="owner-example",
                    current_revision=1,
                    handoff_state="linked",
                )
            )
            connection.execute(
                ConfigurationVersion.__table__.insert().values(
                    tenant_id=scope["tenant_id"],
                    configuration_id="config-example",
                    revision=1,
                    settings={},
                    inherited_fields=[],
                    gaps=[],
                    state="ready",
                    hash="a" * 64,
                )
            )
            connection.execute(
                Run.__table__.insert().values(
                    **scope,
                    run_id="run-example",
                    service_id="security",
                    configuration_id="config-example",
                    configuration_revision=1,
                    binding_id="binding-example",
                    trigger_id="manual",
                    binding_generation=1,
                    input={"capability": "code_review"},
                    deadline_at=now,
                )
            )
            connection.execute(
                AssessmentResult.__table__.insert().values(
                    tenant_id=scope["tenant_id"],
                    run_id="run-example",
                    result_id="result-example",
                    version=1,
                    payload={"code_review": {"findings": [{"id": "retained-finding"}]}},
                )
            )
            connection.execute(
                ResultDetail.__table__.insert().values(
                    tenant_id=scope["tenant_id"],
                    result_id="result-example",
                    payload={"code_review": {"artifacts": [{"id": "patch-example"}]}},
                )
            )
            before = {
                model: connection.execute(select(model)).mappings().all()
                for model in (Configuration, ConfigurationVersion, Run, AssessmentResult, ResultDetail)
            }
        upgrade(pg_url)
        with engine.begin() as connection:
            inspector = inspect(connection)
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == GATEWAY_HEAD
            columns = {column["name"]: column for column in inspector.get_columns(table.name)}
            assert set(columns) == set(table.columns.keys())
            assert isinstance(columns["receipt"]["type"], JSONB)
            assert set(inspector.get_pk_constraint(table.name)["constrained_columns"]) == set(table.primary_key.columns.keys())
            assert inspector.get_foreign_keys(table.name)[0]["constrained_columns"] == ["tenant_id", "result_id"]
            assert connection.execute(select(SecurityRemediation)).all() == []
            for model, rows in before.items():
                assert connection.execute(select(model)).mappings().all() == rows
            reviewed = {
                "tenant_id": scope["tenant_id"],
                "result_id": "result-example",
                "artifact_id": "patch-example",
                "actor_id": "owner-example",
                "updated_at": now,
                "receipt": {"status": "reviewed", "source_revision": "b" * 40, "task_id": "task-example"},
            }
            connection.execute(table.insert().values(**reviewed))
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(table.insert().values(**{**reviewed, "tenant_id": "other-tenant"}))
            retained = connection.execute(select(SecurityRemediation)).mappings().all()
        upgrade(pg_url)
        refused = run_alembic(pg_url, "downgrade", "190_gitlab_automation")
        assert refused.returncode != 0 and HEAD_DOWNGRADE_REFUSAL in refused.stderr
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == GATEWAY_HEAD
            assert connection.execute(select(SecurityRemediation)).mappings().all() == retained
            for model, rows in before.items():
                assert connection.execute(select(model)).mappings().all() == rows
    finally:
        engine.dispose()
