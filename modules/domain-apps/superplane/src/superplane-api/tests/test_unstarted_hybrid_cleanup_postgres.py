"""Original no-effect cleanup preserves intent history without provider writes."""

# ruff: noqa: F811
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.skypilot import SkyPilot

from app.models.controller_workload_submission import ControllerWorkloadSubmission
from app.services import nebius_execution as neo
from tests.test_nebius_execution_postgres import (
    nebius_run as nebius_run,
    registered as registered,
    lifecycle as lifecycle,
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.fixture(autouse=True)
async def workload_table(nebius_run):
    async with nebius_run.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)


@pytest.mark.parametrize("lost_intent", [False, True])
@pytest.mark.parametrize("down_status", ["SUCCEEDED", "FAILED"])
async def test_failed_launch_no_effect_cleanup_preserves_absent_journal(
    nebius_run, monkeypatch, lost_intent, down_status
):
    c = nebius_run
    c.launch_status = "FAILED"
    c.empty_launch = True
    c.down_status = down_status
    reconcile = neo.reconcile_unstarted_hybrid
    monkeypatch.setattr(
        neo, "reconcile_unstarted_hybrid", AsyncMock(return_value=(False, False))
    )
    await c.invoke("launch")
    await c.invoke("down")
    if lost_intent:
        submit_recorded = neo.submit_recorded

        async def old_cleanup(provider, selected, index, **kwargs):
            await submit_recorded(provider, selected, index, unused_cleanup=False)

        monkeypatch.setattr(neo, "submit_recorded", old_cleanup)
        with pytest.raises(OperationRefused, match="WireGuard node key"):
            await c.invoke("cleanup-node-0")
        monkeypatch.setattr(neo, "submit_recorded", submit_recorded)
    monkeypatch.setattr(neo, "reconcile_unstarted_hybrid", reconcile)
    before = list(c.provider_calls)
    if not lost_intent:
        await c.invoke("cleanup-node-0")
        assert c.provider_calls[len(before) :].count("/internal/nebius/inventory") == 1
    for attempt in range(3):
        start = len(c.provider_calls)
        result = await c.invoke()
        if lost_intent and attempt == 0:
            assert c.provider_calls[start:].count("/internal/nebius/inventory") == 1
        if result["operation_state"] == "failed":
            # The independent finalizer still performs its initial discovery,
            # post-enumeration listing, and empty-allocation report query.
            assert c.provider_calls[start:].count("/internal/nebius/inventory") == 3
            break
    assert result["operation_state"] == "failed"
    assert result["cleanup_confirmed"] is True
    assert result["budget_released"] is False
    cleanup = next(
        item for item in result["requests"] if item["action"] == "cleanup-node-0"
    )
    assert cleanup["status"] == "ABSENT" and cleanup["request_id"] is None
    assert not cleanup["observed"]
    assert not any(
        path in {"/launch", "/down", "/internal/nebius/hybrid-action"}
        for path in c.provider_calls[len(before) :]
    )
    assert c.cloud.commands == {} and c.hybrid_requests == {}
    async with c.connections.connect() as connection:
        rows = await connection.fetch(
            "SELECT operation_kind,request_id FROM controller_provider_requests WHERE operation_id=$1",
            c.operation_id,
        )
        assert len(rows) == 3
        assert (
            next(row for row in rows if row["operation_kind"] == "cleanup-node-0")[
                "request_id"
            ]
            is None
        )
        assert (
            await connection.fetchval(
                "SELECT outcome FROM harness_provider_call_intent WHERE operation_id=$1 AND operation_kind='cleanup-node-0'",
                c.operation_id,
            )
            == "absent: No hybrid submission; original terminal down and fresh compute absence"
        )
        assert await connection.fetchval(
            "SELECT closed_at IS NOT NULL FROM harness_operation_leases WHERE operation_id=$1",
            c.operation_id,
        )
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "retained"
        )


@pytest.mark.parametrize("history", ["available", "missing"])
async def test_successful_launch_before_hybrid_setup_cleans_without_gateway_command(
    nebius_run,
    monkeypatch,
    history,
):
    c = nebius_run
    await c.invoke("launch")
    await c.invoke("down")
    if history == "missing":
        status = AsyncMock(
            side_effect=OperationRefused("SkyPilot request identity unavailable")
        )
        monkeypatch.setattr(SkyPilot, "status", status)
    await c.invoke("cleanup-node-0")
    await c.invoke("cleanup-node-1")
    result = await c.invoke()
    assert result["operation_state"] == "failed" and result["cleanup_confirmed"]
    assert [
        item["status"]
        for item in result["requests"]
        if item["action"].startswith("cleanup-node-")
    ] == ["ABSENT", "ABSENT"]
    assert c.cloud.commands == {} and c.hybrid_requests == {}

    if history == "missing":
        status.assert_not_awaited()
    async with c.connections.connect() as connection:
        rows = await connection.fetch(
            "SELECT operation_kind,outcome FROM harness_provider_call_intent WHERE operation_id=$1 AND operation_kind IN ('launch','delete_cluster')",
            c.operation_id,
        )
        assert len(rows) == 2 and all(
            row["outcome"].startswith("succeeded:") for row in rows
        )


@pytest.mark.parametrize(
    "barrier",
    [
        "present",
        "metadata",
        "workload",
        "active-request",
        "native-intent",
        "missing-launch-handle",
    ],
)
async def test_unstarted_cleanup_refuses_any_remaining_exposure(
    nebius_run, monkeypatch, barrier
):
    c = nebius_run
    c.launch_status = "FAILED"
    c.empty_launch = True
    monkeypatch.setattr(
        neo, "reconcile_unstarted_hybrid", AsyncMock(return_value=(False, False))
    )
    await c.invoke("launch")
    await c.invoke("down")
    if barrier == "present":
        c.cloud.exists = True
    elif barrier == "active-request":
        monkeypatch.setattr(SkyPilot, "status", AsyncMock(return_value="RUNNING"))
    elif barrier == "native-intent":
        async with c.connections.connect() as connection:
            await connection.execute(
                "INSERT INTO harness_provider_call_intent(idempotency_key,operation_id,org_id,workspace_id,job_id,attempt_id,fence_token,provider,operation_kind,target,stage) SELECT 'orphan-hybrid-intent',operation_id,org_id,workspace_id,job_id,attempt_id,fence_token,provider,'wireguard-node-0',target,'intended' FROM harness_provider_call_intent WHERE operation_id=$1 AND operation_kind='launch'",
                c.operation_id,
            )
    elif barrier == "missing-launch-handle":
        async with c.connections.connect() as connection:
            await connection.execute(
                "UPDATE controller_provider_requests SET request_id=NULL WHERE operation_id=$1 AND operation_kind='launch'",
                c.operation_id,
            )
    elif barrier == "metadata":
        async with c.connections.connect() as connection:
            raw = await connection.fetchval(
                "SELECT observation FROM controller_execution_accounting WHERE operation_id=$1",
                c.operation_id,
            )
            data = json.loads(raw) if isinstance(raw, str) else raw
            data["nebius_execution"]["steps"] = {
                "wireguard-node-0": {"state": "uncertain"}
            }
            await connection.execute(
                "UPDATE controller_execution_accounting SET observation=$2::json WHERE operation_id=$1",
                c.operation_id,
                json.dumps(data),
            )
    else:
        async with c.connections.connect() as connection:
            raw = await connection.fetchval(
                "SELECT request_payload FROM harness_operations WHERE operation_id=$1",
                c.operation_id,
            )
            request = json.loads(raw) if isinstance(raw, str) else raw
            await connection.execute(
                "INSERT INTO controller_workload_submissions(operation_id,kind,namespace,name,org_id,workspace_id,allocation_id,plan_digest,step_key,attempt_id,fence_token,body,body_sha256) VALUES($1,'Pod','fixture','fixture',$2,$3,$4,$5,'fixture','fixture',1,'{}',$5)",
                c.operation_id,
                str(c.org_id),
                str(c.workload_id),
                request["parameters"]["allocation_id"],
                "a" * 64,
            )
    with pytest.raises(OperationRefused):
        await c.invoke("cleanup-node-0")
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1 AND operation_kind='cleanup-node-0'",
                c.operation_id,
            )
            == 0
        )
    assert c.cloud.commands == {}


async def test_resolved_effects_still_require_fresh_finalizer_absence(nebius_run):
    c = nebius_run
    c.launch_status = "FAILED"
    c.empty_launch = True
    await c.invoke("launch")
    await c.invoke("down")
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT outcome FROM harness_provider_call_intent WHERE operation_id=$1 AND operation_kind='launch'",
                c.operation_id,
            )
        ).startswith("absent:")
    c.cloud.exists = True
    result = await c.invoke()
    assert result["operation_state"] == "running"
    assert not result["cleanup_confirmed"] and not result["budget_released"]
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT closed_at FROM harness_operation_leases WHERE operation_id=$1",
                c.operation_id,
            )
            is None
        )


async def test_response_timeout_keeps_finalizer_and_atomic_settlement_joined(
    nebius_run, monkeypatch
):
    from fastapi import HTTPException
    from app.routers import proxy

    c = nebius_run
    c.launch_status = "FAILED"
    c.empty_launch = True
    await c.invoke("launch")
    await c.invoke("down")
    before = len(c.provider_calls)
    timeout = asyncio.timeout
    response_timeouts = []

    def controlled_timeout(delay):
        timer = timeout(None if delay == 25 else delay)
        if delay == 25:
            response_timeouts.append(timer)
        return timer

    original_finalizer = neo.NebiusFinalizer.__call__

    async def delayed_finalizer(self, *args, **kwargs):
        # Expire the real HTTP timeout only after the finite completion begins.
        response_timeouts[-1].reschedule(asyncio.get_running_loop().time() + 0.01)
        await asyncio.sleep(0.05)
        return await original_finalizer(self, *args, **kwargs)

    monkeypatch.setattr(proxy.asyncio, "timeout", controlled_timeout)
    monkeypatch.setattr(neo.NebiusFinalizer, "__call__", delayed_finalizer)
    with pytest.raises(HTTPException) as failure:
        await c.invoke()
    assert failure.value.status_code == 503
    assert not any(
        path in {"/launch", "/down", "/internal/nebius/hybrid-action"}
        for path in c.provider_calls[before:]
    )
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT state FROM harness_operations WHERE operation_id=$1",
                c.operation_id,
            )
            == "failed"
        )
        assert await connection.fetchval(
            "SELECT closed_at IS NOT NULL FROM harness_operation_leases WHERE operation_id=$1",
            c.operation_id,
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM operation_settlement_receipts WHERE operation_id=$1",
                c.operation_id,
            )
            == 1
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1",
                c.operation_id,
            )
            == 2
        )


async def test_response_timeout_during_cleanup_preflight_keeps_original_submission(
    nebius_run, monkeypatch
):
    from fastapi import HTTPException
    from app.routers import proxy

    c = nebius_run
    for action in ("launch", "wireguard-node-0", "wireguard-gateway-0"):
        await c.invoke(action)
    c.hybrid_status = "FAILED"
    await c.invoke("join-node-0")
    await c.invoke("down")
    commands = len(c.cloud.commands)
    original_timeout = asyncio.timeout
    response_timeouts = []

    def controlled_timeout(delay):
        timer = original_timeout(None if delay == 25 else delay)
        if delay == 25:
            response_timeouts.append(timer)
        return timer

    original_managed = neo.IssueNebiusProvider.managed
    delayed = False

    async def slow_preflight(self, index):
        nonlocal delayed
        if not delayed:
            delayed = True
            async with c.connections.connect() as connection:
                assert (
                    await connection.fetchval(
                        "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1 AND operation_kind='cleanup-node-0'",
                        c.operation_id,
                    )
                    == 0
                )
            response_timeouts[-1].reschedule(asyncio.get_running_loop().time() + 0.01)
            await asyncio.sleep(0.05)
        return await original_managed(self, index)

    monkeypatch.setattr(proxy.asyncio, "timeout", controlled_timeout)
    monkeypatch.setattr(neo.IssueNebiusProvider, "managed", slow_preflight)
    with pytest.raises(HTTPException) as failure:
        await c.invoke("cleanup-node-0")
    assert failure.value.status_code == 503
    assert delayed and len(c.cloud.commands) == commands + 1
    async with c.connections.connect() as connection:
        rows = await connection.fetch(
            "SELECT request_id FROM controller_provider_requests WHERE operation_id=$1 AND operation_kind='cleanup-node-0'",
            c.operation_id,
        )
        assert len(rows) == 1 and rows[0]["request_id"]
    # The original request ID is observed; a retry cannot send a second command.
    await c.invoke("cleanup-node-0")
    result = await c.invoke()
    assert result["operation_state"] == "failed"
    assert result["cleanup_confirmed"] and result["budget_released"]
    assert len(c.cloud.commands) == commands + 1


async def test_cleanup_preflight_still_stops_at_original_operation_deadline(
    nebius_run, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from fastapi import HTTPException

    c = nebius_run
    for action in ("launch", "wireguard-node-0", "wireguard-gateway-0"):
        await c.invoke(action)
    c.hybrid_status = "FAILED"
    await c.invoke("join-node-0")
    await c.invoke("down")
    commands = len(c.cloud.commands)
    deadline = datetime.now(UTC) + timedelta(seconds=0.2)
    entered = False
    original_managed = neo.IssueNebiusProvider.managed

    async def slow_preflight(self, index):
        nonlocal entered
        entered = True
        await asyncio.sleep(1)
        return await original_managed(self, index)

    monkeypatch.setattr(neo.Plan, "operation_deadline", lambda *_: deadline)
    monkeypatch.setattr(neo.IssueNebiusProvider, "managed", slow_preflight)
    with pytest.raises(HTTPException) as failure:
        await c.invoke("cleanup-node-0")
    assert failure.value.status_code == 503
    assert entered and len(c.cloud.commands) == commands
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1 AND operation_kind='cleanup-node-0'",
                c.operation_id,
            )
            == 0
        )
    assert c.cloud.managed
