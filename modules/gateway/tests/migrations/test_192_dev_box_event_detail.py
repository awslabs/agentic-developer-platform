"""A Dev Box event can carry why it happened, and events recorded before the upgrade survive it."""

import sqlalchemy as sa

from tests.migrations.conftest_postgres import upgrade
from tests.migrations.head_contract import GATEWAY_HEAD

SEED = (
    "INSERT INTO organizations (id, name, aws_accounts, role_mappings, settings, created_at)"
    " VALUES ('org', 'Org', '[]', '{}', '{}', now());",
    "INSERT INTO users (id, org_id, team_id, email, created_at) VALUES ('owner', 'org', '', 'owner@example.test', now());",
    "INSERT INTO dev_box_template_versions (id, name, revision, profile, instance_size, disk_gb, approved)"
    " VALUES ('template', 'assistant', 'r1', 'crew', 't3.small', 40, true);",
    "INSERT INTO dev_boxes (id, user_id, org_id, deployment_id, template_id, template_revision, profile, status,"
    " desired_state, observed_state, machine_generation, created_at)"
    " VALUES ('box', 'owner', 'org', 'deployment', 'template', 'r1', 'crew', 'running', 'stopped', 'running', 1, now());",
    "INSERT INTO dev_box_operations (id, box_id, user_id, org_id, deployment_id, machine_generation, action, status,"
    " idempotency_key, request_digest, actor_user_id, provider_token, progress, retries, created_at)"
    " VALUES ('operation', 'box', 'owner', 'org', 'deployment', 1, 'stop', 'succeeded', 'stop-1', 'digest', 'owner',"
    " 'token', 'instance_observed', 0, now());",
    "INSERT INTO dev_box_events (id, box_id, user_id, org_id, deployment_id, machine_generation, operation_id,"
    " event_type, created_at)"
    " VALUES ('event', 'box', 'owner', 'org', 'deployment', 1, 'operation', 'pre_stop_checkpoint_failed', now());",
)


def test_event_detail_is_added_without_disturbing_recorded_events(pg_url):
    upgrade(pg_url, "191_l5_security_remediation")
    engine = sa.create_engine(pg_url)
    try:
        with engine.begin() as connection:
            assert "detail" not in {column["name"] for column in sa.inspect(connection).get_columns("dev_box_events")}
            for statement in SEED:
                connection.execute(sa.text(statement))
        upgrade(pg_url, "head")
        with engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == GATEWAY_HEAD
            detail = next(column for column in sa.inspect(connection).get_columns("dev_box_events") if column["name"] == "detail")
            assert detail["nullable"] and detail["type"].length == 200
            # A row recorded before the upgrade keeps its outcome and simply has no reason.
            assert connection.execute(sa.text("SELECT event_type, detail FROM dev_box_events WHERE id='event'")).one() == (
                "pre_stop_checkpoint_failed",
                None,
            )
            connection.execute(
                sa.text("UPDATE dev_box_events SET detail=:detail WHERE id='event'"),
                {"detail": "CheckpointRefused: Crew home exceeds the checkpoint size bound"},
            )
            assert connection.scalar(sa.text("SELECT detail FROM dev_box_events WHERE id='event'")).startswith("CheckpointRefused")
    finally:
        engine.dispose()
