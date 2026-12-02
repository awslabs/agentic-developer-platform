"""A crashed worker must not leave its retry behind an active FIFO redelivery."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError

from src.agentauth.bootstrap import BootstrapStore, envelope_digest
from src.agentauth.exit_retention import ExitRetentionError
from src.agentauth.retained_abort_recovery import recover_retained_abort_pods
from src.agentauth.task_delivery import TaskDelivery
from src.orchestration.models import OrchestrationWorkClaim
from src.orchestration.work_admission import recover_exited_claims
from tests.agentauth.test_abort_reconciliation import AUTHORITY, EVENTS, INVOCATION, TENANT, execution, put_event, read_event
from tests.agentauth.test_abort_reconciliation import client as client_fixture
from tests.orchestration import test_work_claims as fixtures
from tests.orchestration.test_work_admission import start

client = client_fixture
engine = fixtures.engine
session = fixtures.session
session_factory = fixtures.session_factory


@pytest.fixture
def crashed(client, monkeypatch):
    monkeypatch.setenv("WEBHOOK_EVENTS_TABLE", EVENTS)
    raw = execution()
    raw.pop("abort_command_id")
    raw.pop("abort_requested_at", None)
    client.put_item(TableName=AUTHORITY, Item=raw)
    put_event(client)
    store = BootstrapStore(table_name=AUTHORITY, dynamodb_client=client)
    hint = dict(name=raw["pod_name"]["S"], uid=raw["workload_binding"]["S"], tenant_id=TENANT, invocation_id=INVOCATION)
    retention = SimpleNamespace(retain=Mock(), release=Mock(), discover=Mock(return_value=([hint], "")))
    workloads = SimpleNamespace(has_exited=Mock(return_value=True), exit_retention=retention)
    return SimpleNamespace(store=store, raw=raw, workloads=workloads, retention=retention, hint=hint)


async def claim(session):
    receipt = await start(session, run=INVOCATION, org=TENANT)
    return await session.get(OrchestrationWorkClaim, receipt["claim_id"])


async def recover(session, ctx):
    return await recover_exited_claims(session, store=ctx.store, workloads=ctx.workloads)


@pytest.mark.parametrize("prior,outcome", [("in_progress", "failed"), ("complete", "complete"), ("failed", "failed")])
async def test_terminal_outcome_is_durable_before_claim_release(session, crashed, prior, outcome, monkeypatch):
    from src.orchestration import work_admission

    ctx = crashed
    row = await claim(session)
    put_event(ctx.store.client, status=prior)
    original = work_admission.release_work

    async def release(*args, **kwargs):
        assert read_event(ctx.store.client)["status"] == {"S": outcome}
        raw = ctx.store._read(f"TENANT#{TENANT}", f"EXEC#{INVOCATION}")
        assert raw["status"] == {"S": "completed"}
        assert raw["terminal_outcome"] == {"S": outcome}
        assert "abort_command_id" not in raw
        return await original(*args, **kwargs)

    monkeypatch.setattr(work_admission, "release_work", release)
    assert (await recover(session, ctx)).released == 1
    assert row.release_reason == ("completed" if outcome == "complete" else "failed")
    ctx.retention.retain.assert_called_once_with(**ctx.hint)
    # Cleanup is independently discoverable after SQL ownership has been released.
    assert recover_retained_abort_pods(store=ctx.store, workloads=ctx.workloads, events_table=EVENTS)[0] == 1
    ctx.retention.release.assert_called_once_with(**ctx.hint)


async def test_fifo_retry_advances_after_protected_terminal_repair(session, crashed):
    ctx = crashed
    await claim(session)
    sqs = boto3.client("sqs", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing")
    url = sqs.create_queue(QueueName="worker-exit.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    for index, invocation in enumerate([INVOCATION, "next-attempt"]):
        body = {"message_id": invocation, "tenant_id": TENANT}
        digest = {"S": envelope_digest(body)}
        ctx.store.client.put_item(
            TableName=AUTHORITY,
            Item={
                "pk": {"S": f"INVOCATION#{invocation}"},
                "sk": {"S": "DISPATCH"},
                "tenant_id": {"S": TENANT},
                "envelope_digest": digest,
            },
        )
        if index == 0:
            ctx.raw["envelope_digest"] = digest
            ctx.store.client.put_item(TableName=AUTHORITY, Item=ctx.raw)
        sqs.send_message(QueueUrl=url, MessageBody=json.dumps(body), MessageGroupId="same-story", MessageDeduplicationId=str(index))
    assert (await recover(session, ctx)).released == 1
    delivery = TaskDelivery(store=ctx.store, sqs=sqs, queue_url=url)
    assert delivery.acquire("replacement-pod", wait_seconds=0) is None
    assert delivery.read("replacement-pod")["state"] == "acknowledged"
    assert json.loads(delivery.acquire("retry-pod", wait_seconds=0))["message_id"] == "next-attempt"


@pytest.mark.parametrize("committed", [False, True])
async def test_write_outage_or_lost_response_keeps_claim_for_retry(session, crashed, monkeypatch, committed):
    ctx = crashed
    row = await claim(session)
    original = ctx.store.client.transact_write_items

    def unavailable(**kwargs):
        if committed:
            original(**kwargs)
        raise EndpointConnectionError(endpoint_url="https://authority.test")

    monkeypatch.setattr(ctx.store.client, "transact_write_items", unavailable)
    assert (await recover(session, ctx)).released == 0
    assert row.state == "held"
    ctx.retention.retain.assert_called_once_with(**ctx.hint)
    ctx.retention.release.assert_not_called()
    monkeypatch.setattr(ctx.store.client, "transact_write_items", original)
    ctx.store = BootstrapStore(table_name=AUTHORITY, dynamodb_client=ctx.store.client)
    assert (await recover(session, ctx)).released == 1
    assert read_event(ctx.store.client)["status"] == {"S": "failed"}


async def test_replacement_binding_wins_atomic_repair_race(session, crashed, monkeypatch):
    ctx = crashed
    row = await claim(session)
    original = ctx.store.client.transact_write_items

    def replace(**kwargs):
        raw = {**ctx.raw, "workload_binding": {"S": "different-pod"}}
        ctx.store.client.put_item(TableName=AUTHORITY, Item=raw)
        return original(**kwargs)

    monkeypatch.setattr(ctx.store.client, "transact_write_items", replace)
    assert (await recover(session, ctx)).released == 0
    assert row.state == "held"
    assert read_event(ctx.store.client)["status"] == {"S": "in_progress"}


async def test_live_or_missing_worker_never_retires_authority(session, crashed):
    ctx = crashed
    row = await claim(session)
    ctx.workloads.has_exited.return_value = False
    assert (await recover(session, ctx)).released == 0
    assert row.state == "held"
    ctx.retention.retain.assert_not_called()
    assert read_event(ctx.store.client)["status"] == {"S": "in_progress"}


@pytest.mark.parametrize("status", ["revoked", "cancelled"])
async def test_inactive_authority_preserves_existing_positive_exit_release(session, crashed, status):
    ctx = crashed
    row = await claim(session)
    ctx.store.client.put_item(TableName=AUTHORITY, Item={**ctx.raw, "status": {"S": status}})
    assert (await recover(session, ctx)).released == 1
    assert row.state == "released"
    ctx.retention.retain.assert_not_called()
    assert ctx.store._read(f"TENANT#{TENANT}", f"EXEC#{INVOCATION}")["status"] == {"S": status}


async def test_deletion_racing_retention_can_still_record_verified_exit(session, crashed):
    ctx = crashed
    await claim(session)
    ctx.retention.retain.side_effect = ExitRetentionError("pod deletion already started")
    assert (await recover(session, ctx)).released == 1
    assert read_event(ctx.store.client)["status"] == {"S": "failed"}
