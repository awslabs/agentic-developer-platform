"""Original historical requests remain observable without replay or new handles."""

# ruff: noqa: F811
import json
from unittest.mock import AsyncMock

import pytest
from harness_jobs.identity import OperationRefused
from sqlalchemy import select

from app.models.controller_workload_submission import ControllerWorkloadSubmission
from app.models.deployment import Deployment
from app.services import cancelled_execution_cleanup as cleanup
from app.services import deployment_operations, nebius_execution
from tests.test_nebius_execution_postgres import (
    nebius_run as nebius_run,
    registered as registered,
    lifecycle as lifecycle,
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


async def recover(c, monkeypatch, sky_factory):
    monkeypatch.setattr(cleanup, "async_session_factory", c.sessions)
    monkeypatch.setattr(cleanup, "SkyPilot", sky_factory)
    monkeypatch.setattr(cleanup.OwnerContext, "consent", AsyncMock())
    async with c.connections.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
            c.operation_id,
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
    before = list(c.provider_calls)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            intent = await db.scalar(
                select(Deployment).where(Deployment.id == c.deployment_id)
            )
            await cleanup.observe_cancelled(
                c.api_request,
                c.composition,
                intent,
                deployment_operations.stored_preview(intent),
                c.operation_id,
            )
    assert not any(
        p
        in {
            "/launch",
            "/down",
            "/internal/nebius/hybrid-action",
            "/internal/aws-hybrid/hybrid-action",
        }
        for p in c.provider_calls[len(before) :]
    )
    async with c.connections.connect() as connection:
        return await connection.fetchval(
            "SELECT state FROM harness_operations WHERE operation_id=$1", c.operation_id
        )


@pytest.mark.parametrize(
    "change", [None, "active", "success", "scope", "deadline", "digest"]
)
async def test_archived_wireguard_handle_observation(nebius_run, monkeypatch, change):
    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    c.hybrid_status = c.down_status = "FAILED"
    monkeypatch.setattr(
        nebius_execution,
        "reconcile_failed_step",
        AsyncMock(return_value=(False, False)),
    )
    await c.invoke("launch")
    await c.invoke("wireguard-node-0")
    await c.invoke("down")
    async with c.connections.connect() as connection:
        raw = await connection.fetchval(
            "SELECT observation FROM controller_execution_accounting WHERE operation_id=$1",
            c.operation_id,
        )
        metadata = json.loads(raw) if isinstance(raw, str) else raw
        handle = metadata["nebius_execution"]["steps"]["wireguard-node-0"]["handle"]
        handle["script_sha256"] = "0" * 64
        handle["deadline"] = 1 if change != "deadline" else 9999999999
        if change == "scope":
            handle["operation_id"] = "different-original-operation"
        if change == "digest":
            handle["script_sha256"] = "not-a-digest"
        await connection.execute(
            "UPDATE controller_execution_accounting SET observation=$2::json WHERE operation_id=$1",
            c.operation_id,
            json.dumps(metadata),
        )
    original_sky = nebius_execution.SkyPilot
    observed = AsyncMock(
        return_value="RUNNING"
        if change == "active"
        else "SUCCEEDED"
        if change == "success"
        else None
    )

    def sky(*args, **kwargs):
        value = original_sky(*args, **kwargs)
        status = value.status_observation

        async def read(request_id):
            if request_id == handle["request_id"]:
                return await observed(request_id)
            return await status(request_id)

        value.status_observation = read
        return value

    state = await recover(c, monkeypatch, sky)
    assert state == ("cancelled" if change is None else "running")
    if change in {"scope", "deadline", "digest"}:
        observed.assert_not_called()
    async with c.connections.connect() as connection:
        after = await connection.fetchval(
            "SELECT observation FROM controller_execution_accounting WHERE operation_id=$1",
            c.operation_id,
        )
        after = json.loads(after) if isinstance(after, str) else after
        assert (
            after["nebius_execution"]["steps"]["wireguard-node-0"]["handle"] == handle
        )


@pytest.mark.parametrize("nebius_run", ["aws"], indirect=True)
@pytest.mark.parametrize("change", [None, "active", "transport", "resource"])
async def test_lost_lone_launch_handle_requires_request_and_resource_absence(
    nebius_run, monkeypatch, change
):
    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    c.launch_status = "FAILED"
    c.empty_launch = True
    await c.invoke("launch")
    async with c.connections.connect() as connection:
        await connection.execute(
            "UPDATE controller_provider_requests SET request_id=NULL WHERE operation_id=$1",
            c.operation_id,
        )
        assert (
            await connection.fetchval(
                "SELECT stage FROM harness_provider_call_intent WHERE operation_id=$1",
                c.operation_id,
            )
            == "intended"
        )
    original_sky = nebius_execution.SkyPilot
    observed = AsyncMock(
        return_value=True,
        side_effect=OperationRefused("Exact-cluster request history unresolved")
        if change in {"active", "transport"}
        else None,
    )

    def sky(*args, **kwargs):
        value = original_sky(*args, **kwargs)
        value.cluster_requests_absent = observed
        return value

    if change == "resource":
        c.cloud.exists = True
    state = await recover(c, monkeypatch, sky)
    assert state == ("cancelled" if change is None else "running")
    assert observed.await_count > 0
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT request_id FROM controller_provider_requests WHERE operation_id=$1",
                c.operation_id,
            )
            is None
        )
        if change is None:
            raw = await connection.fetchval(
                "SELECT accounting FROM harness_recovery_settlements WHERE operation_id=$1",
                c.operation_id,
            )
            accounting = json.loads(raw) if isinstance(raw, str) else raw
            assert accounting["release_permitted"] is False
