"""Exercise the real PostgreSQL upgrade and reverse migration."""

from sqlalchemy import create_engine, inspect, text

from tests.migrations.conftest_postgres import downgrade, upgrade


def test_supervisor_upgrade_roundtrip(pg_url):
    upgrade(pg_url, "208_flow_supervisor")
    engine = create_engine(pg_url)
    with engine.connect() as db:
        tables = inspect(db).get_table_names()
        assert "orchestration_supervisors" in tables
        assert "orchestration_supervisor_checks" in tables
        assert "orchestration_supervisor_guidance" in tables
        assert (
            db.scalar(text("SELECT canonical_model_id FROM persona_platform_defaults WHERE persona_key = 'agent-task-flow-supervisor'"))
            == "global.anthropic.claude-opus-5-5"
        )
        defaults = {c["name"]: c["default"] for c in inspect(db).get_columns("orchestration_supervisor_checks")}
        assert defaults["cost_settled"] == "false"
        assert defaults["reservation_released"] == "false"
    engine.dispose()
    downgrade(pg_url, "207_product_insights_policy")
    with engine.connect() as db:
        assert "orchestration_supervisors" not in inspect(db).get_table_names()
        assert db.scalar(text("SELECT count(*) FROM persona_platform_defaults WHERE persona_key = 'agent-task-flow-supervisor'")) == 0
    engine.dispose()
    upgrade(pg_url, "208_flow_supervisor")
