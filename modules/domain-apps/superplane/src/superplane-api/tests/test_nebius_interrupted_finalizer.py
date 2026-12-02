"""Interrupted original callbacks fail their query; only new reads prove absence."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.services import nebius_execution as neo
from harness_jobs.execution import CallOutcome
from harness_jobs.identity import OperationRefused
from harness_jobs.inventory import ProviderEnumeration


@pytest.fixture
def interrupted():
    lease = SimpleNamespace(
        org_id="org",
        workspace_id="workspace",
        operation_id="operation",
        attempt_id="attempt",
        holder="executor",
        fence_token=7,
    )
    row = dict(
        operation_id="operation",
        attempt_id="attempt",
        executor_id="executor",
        fence_token=7,
        generation=3,
        query_id="a" * 32,
        provider="nebius",
    )
    connection = SimpleNamespace(
        fetch=AsyncMock(return_value=[row]),
        fetchval=AsyncMock(return_value=3),
    )

    @asynccontextmanager
    async def connect():
        yield connection

    context = SimpleNamespace(
        verify=AsyncMock(),
        record=SimpleNamespace(is_terminal=False),
        operation=SimpleNamespace(
            grant=SimpleNamespace(lease=lease),
            request=SimpleNamespace(parameters={"allocation_id": "allocation"}),
        ),
        owner=SimpleNamespace(operation_connect=connect),
    )
    finalizer = SimpleNamespace(
        authority=SimpleNamespace(fail_provider_enumeration=AsyncMock())
    )
    return context, finalizer, connection, row


async def test_interrupted_same_grant_records_failure_only(interrupted):
    context, finalizer, connection, row = interrupted
    await neo.fail_interrupted_listings(finalizer, context)
    context.verify.assert_awaited_once_with(require_active=True)
    finalizer.authority.fail_provider_enumeration.assert_awaited_once_with(
        connection,
        context.operation.grant.lease,
        attempt=ProviderEnumeration(row["query_id"], "nebius", 3),
    )
    assert connection.fetch.call_args.args[1:] == ("org", "workspace", "allocation")


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation_id", "foreign"),
        ("attempt_id", "foreign"),
        ("executor_id", "foreign"),
        ("fence_token", 6),
        ("generation", 2),
        ("provider", "foreign"),
    ],
)
async def test_refuses_foreign_or_stale_before_any_failure(interrupted, field, value):
    context, finalizer, connection, row = interrupted
    connection.fetch.return_value = [row.copy(), {**row, field: value}]
    with pytest.raises(OperationRefused):
        await neo.fail_interrupted_listings(finalizer, context)
    finalizer.authority.fail_provider_enumeration.assert_not_awaited()


async def test_refuses_terminal_operation(interrupted):
    context, finalizer, connection, _ = interrupted
    context.record.is_terminal = True
    with pytest.raises(OperationRefused):
        await neo.fail_interrupted_listings(finalizer, context)
    finalizer.authority.fail_provider_enumeration.assert_not_awaited()


async def test_revoked_authority_cannot_fail_listing(interrupted):
    context, finalizer, connection, _ = interrupted
    context.verify.side_effect = OperationRefused("revoked")
    with pytest.raises(OperationRefused):
        await neo.fail_interrupted_listings(finalizer, context)
    connection.fetch.assert_not_awaited()
    finalizer.authority.fail_provider_enumeration.assert_not_awaited()


async def test_confirmed_call_does_not_poll_any_provider(interrupted, monkeypatch):
    context, _, connection, _ = interrupted
    monkeypatch.setattr(
        neo,
        "read_call",
        AsyncMock(return_value=SimpleNamespace(outcome=CallOutcome.SUCCEEDED)),
    )
    provider = SimpleNamespace(
        execution_pool=SimpleNamespace(acquire=context.owner.operation_connect),
        sky=SimpleNamespace(status=AsyncMock()),
        aws=AsyncMock(),
        backend=SimpleNamespace(hybrid_action_status=AsyncMock()),
    )
    for kind in ("launch", "delete_cluster", "cleanup-node-0", "join-node-0"):
        assert await neo.status_for(
            provider,
            {
                "idempotency_key": "original",
                "operation_kind": kind,
                "request_id": "original-request",
            },
        ) == ("SUCCEEDED", None)
    provider.sky.status.assert_not_awaited()
    provider.aws.assert_not_awaited()
    provider.backend.hybrid_action_status.assert_not_awaited()


async def test_new_observation_defers_finalizer_until_next_get(
    interrupted, monkeypatch
):
    context, _, connection, _ = interrupted
    connection.fetchval = AsyncMock(return_value=True)
    connection.execute = AsyncMock()
    context.record.operation_id = "operation"
    context.record.state = SimpleNamespace(value="running")
    deadline = datetime.now(timezone.utc) + timedelta(minutes=1)
    context.operation.grant.lease.expires_at = deadline
    context.intent = SimpleNamespace(id="deployment", workload_kind="batch")
    context.target = {
        "registered_binding": dict.fromkeys(
            (
                "cluster_arn",
                "endpoint",
                "namespace",
                "region",
                "credential_reference_id",
                "role_arn",
            ),
            "registered",
        )
    }
    row = {
        "operation_kind": "delete_cluster",
        "request_id": "request",
        "idempotency_key": "original",
    }
    context.journal = AsyncMock(return_value=[row])
    plan = SimpleNamespace(
        cluster_name="cluster",
        data={"compute_connection": {}, "node_count": 1},
        hybrid={},
        operation_deadline=lambda _: deadline,
    )
    monkeypatch.setattr(neo.Plan, "read", lambda *_: plan)
    sky = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(neo, "SkyPilot", lambda *_args, **_kwargs: sky)
    workspace = SimpleNamespace(approved_workload=lambda *_: [])
    # Keep the real provider's orchestration hooks while replacing external I/O.
    provider = object.__new__(neo.IssueNebiusProvider)
    provider.context = context
    provider.plan = plan
    provider.load = AsyncMock()
    provider.workspace = workspace
    provider.meta = {}
    monkeypatch.setattr(neo, "IssueNebiusProvider", lambda *_: provider)
    finalizer = AsyncMock(return_value=None)
    monkeypatch.setattr(neo, "NebiusFinalizer", lambda *_: finalizer)
    fail_interrupted = AsyncMock()
    monkeypatch.setattr(neo, "fail_interrupted_listings", fail_interrupted)
    monkeypatch.setattr(neo, "status_for", AsyncMock(return_value=("SUCCEEDED", None)))
    monkeypatch.setattr(neo, "observe", AsyncMock(side_effect=[True, None]))
    monkeypatch.setattr(
        neo,
        "read_call",
        AsyncMock(return_value=SimpleNamespace(outcome=CallOutcome.SUCCEEDED)),
    )
    monkeypatch.setattr(
        neo,
        "admitted_steps",
        lambda _: [SimpleNamespace(operation_kind="delete_cluster")],
    )
    await neo.execute(context, None)
    finalizer.assert_not_awaited()
    fail_interrupted.assert_not_awaited()
    await neo.execute(context, None)
    finalizer.assert_awaited_once()
    fail_interrupted.assert_awaited_once()
