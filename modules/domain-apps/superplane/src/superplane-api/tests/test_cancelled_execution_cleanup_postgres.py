"""Owner cancellation resumes real native fencing; provider transport is read-only."""

# ruff: noqa: F811
import json
import asyncio
from unittest.mock import AsyncMock

import pytest
from harness_jobs.identity import OperationRefused
from sqlalchemy import select

from app.models.deployment import Deployment
from app.services import cancelled_execution_cleanup as cleanup
from app.services import deployment_operations, nebius_execution, workload_cancellation
from tests.test_nebius_execution_postgres import (
    nebius_run as nebius_run,
    registered as registered,
    lifecycle as lifecycle,
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.mark.parametrize("effect", [None, "capacity", "provider-request"])
async def test_expired_owner_cancellation_before_first_call(
    nebius_run, monkeypatch, effect
):
    from harness_jobs.leases import acquire
    from app.models.controller_workload_submission import ControllerWorkloadSubmission

    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    monkeypatch.setattr(cleanup, "async_session_factory", c.sessions)
    monkeypatch.setattr(workload_cancellation, "async_session_factory", c.sessions)
    monkeypatch.setattr(cleanup.OwnerContext, "consent", AsyncMock())
    sky = AsyncMock(side_effect=AssertionError("No provider client expected"))
    monkeypatch.setattr(cleanup, "SkyPilot", sky)
    async with c.connections.connect() as connection:
        await acquire(
            connection,
            operation_id=c.operation_id,
            holder="original-no-call-holder",
            attempt_id="original-no-call-attempt",
        )
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:

            async def cancel():
                return await workload_cancellation.cancel(
                    c.api_request,
                    db,
                    c.org_id,
                    c.workload_id,
                    c.deployment_id,
                    c.operation_id,
                    kind="batch",
                )

            active = await cancel()
            assert active["budget_released"] is False
            async with c.connections.connect() as connection:
                await connection.execute(
                    "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
                    c.operation_id,
                )
                intent = await db.get(Deployment, c.deployment_id)
                original = deployment_operations.stored_preview(intent)
                # The original admitted plan carries the exact cluster name.
                import hashlib

                cluster = (
                    "sp-"
                    + hashlib.sha256(
                        json.dumps(
                            [
                                str(c.org_id),
                                str(c.workload_id),
                                original.request.parameters["allocation_id"],
                            ]
                        ).encode()
                    ).hexdigest()[:32]
                )
                if effect == "capacity":
                    await connection.execute(
                        "INSERT INTO controller_capacity VALUES($1,$2,$3,'ready')",
                        str(c.org_id),
                        str(c.workload_id),
                        cluster,
                    )
                elif effect == "provider-request":
                    await connection.execute(
                        "INSERT INTO controller_provider_requests(idempotency_key,operation_id,org_id,workspace_id,cluster_name,operation_kind) VALUES('unexpected',$1,$2,$3,$4,'launch')",
                        c.operation_id,
                        str(c.org_id),
                        str(c.workload_id),
                        cluster,
                    )
            await cancel()
            async with c.connections.connect() as connection:
                ready = await connection.fetchval(
                    "SELECT count(*) FROM harness_execution_audit WHERE operation_id=$1 AND event='recovery.cancellation_ready'",
                    c.operation_id,
                )
                assert ready == (0 if effect else 1)
                assert (
                    await connection.fetchval(
                        "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1",
                        c.operation_id,
                    )
                    == 0
                )
                assert (
                    await connection.fetchval(
                        "SELECT count(*) FROM harness_recovery_settlements WHERE operation_id=$1",
                        c.operation_id,
                    )
                    == 0
                )
            if not effect:
                closed = await cancel()
                assert closed["operation_state"] == "cancelled"
    sky.assert_not_called()
    assert c.provider_calls == []


@pytest.mark.parametrize(
    "change",
    [
        None,
        "resources",
        "revoked",
        "active",
        "hybrid",
        "foreign-owner",
        "down-failed",
        "down-cancelled",
        "race",
        "revoked-during-read",
        "aged-out",
        "unavailable",
    ],
)
async def test_expired_cancelled_prejoin_observation(nebius_run, monkeypatch, change):
    c = nebius_run
    from app.models.controller_workload_submission import ControllerWorkloadSubmission

    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    c.launch_status = "FAILED"
    c.empty_launch = True
    if change in {"down-failed", "down-cancelled"}:
        c.down_status = "FAILED" if change == "down-failed" else "CANCELLED"
    await c.invoke("launch")
    await c.invoke("down")
    monkeypatch.setattr(cleanup, "async_session_factory", c.sessions)
    monkeypatch.setattr(workload_cancellation, "async_session_factory", c.sessions)
    monkeypatch.setattr(cleanup, "SkyPilot", nebius_execution.SkyPilot)
    monkeypatch.setattr(cleanup.OwnerContext, "consent", AsyncMock())
    status_reads = []
    async with c.connections.connect() as connection:
        if change in {"active", "aged-out", "unavailable", "revoked-during-read"}:
            # Simulate loss of the original down observation. A durable terminal
            # outcome deliberately bypasses provider polling, so it cannot test
            # these transport/authorization faults during a fresh observation.
            await connection.execute(
                "UPDATE harness_provider_call_intent SET stage='intended',outcome=NULL "
                "WHERE operation_id=$1 AND operation_kind='delete_cluster'",
                c.operation_id,
            )
        await connection.execute(
            "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
            c.operation_id,
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
        if change == "revoked":
            await connection.execute(
                "UPDATE workspace_grants SET revoked_at=clock_timestamp() WHERE principal='requester'"
            )
        if change == "foreign-owner":
            await connection.execute(
                "UPDATE harness_approval_consumption SET requester='someone-else' WHERE operation_id=$1",
                c.operation_id,
            )
        if change == "hybrid":
            await connection.execute(
                "UPDATE controller_execution_accounting SET observation=$2::json WHERE operation_id=$1",
                c.operation_id,
                json.dumps(
                    {
                        "nebius_execution": {
                            "activations": {"0": {"activation_id": "retained"}}
                        }
                    }
                ),
            )
    if change == "resources":
        c.cloud.exists = True
    if change in {"active", "aged-out", "unavailable"}:
        original_status = cleanup.SkyPilot

        def sky(*args, **kwargs):
            value = original_status(*args, **kwargs)

            async def observe(request_id):
                status_reads.append(request_id)
                if change == "unavailable":
                    raise OperationRefused("Provider transport unavailable")
                return None if change == "aged-out" else "RUNNING"

            value.status_observation = AsyncMock(
                side_effect=observe,
            )
            return value

        monkeypatch.setattr(cleanup, "SkyPilot", sky)
    if change == "revoked-during-read":
        original_sky = cleanup.SkyPilot

        def sky(*args, **kwargs):
            value = original_sky(*args, **kwargs)
            status = value.status_observation

            async def revoke(request_id):
                status_reads.append(request_id)
                result = await status(request_id)
                async with c.connections.connect() as connection:
                    await connection.execute(
                        "UPDATE workspace_grants SET revoked_at=clock_timestamp() WHERE principal='requester'"
                    )
                return result

            value.status_observation = revoke
            return value

        monkeypatch.setattr(cleanup, "SkyPilot", sky)
    before = list(c.provider_calls)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            intent = await db.scalar(
                select(Deployment).where(Deployment.id == c.deployment_id)
            )
            original = deployment_operations.stored_preview(intent)
            try:
                if change is None:
                    response = await workload_cancellation.cancel(
                        c.api_request,
                        db,
                        c.org_id,
                        c.workload_id,
                        c.deployment_id,
                        c.operation_id,
                        kind="batch",
                    )
                    assert response["cleanup_status"] == "confirmed", response
                    assert response["operation_state"] == "cancelled"
                    assert response["budget_released"] is False
                    from app.services.capacity_requests import cleanup_proven

                    assert await cleanup_proven(
                        c.api_request,
                        db,
                        str(c.org_id),
                        str(c.workload_id),
                        c.operation_id,
                        original.request.parameters["allocation_id"],
                    )
                    replay = await workload_cancellation.cancel(
                        c.api_request,
                        db,
                        c.org_id,
                        c.workload_id,
                        c.deployment_id,
                        c.operation_id,
                        kind="batch",
                    )
                    assert replay["cleanup_status"] == "confirmed"
                    assert replay["operation_state"] == "cancelled"
                elif change == "race":
                    await asyncio.gather(
                        *[
                            cleanup.observe_cancelled(
                                c.api_request,
                                c.composition,
                                intent,
                                original,
                                c.operation_id,
                            )
                            for _ in range(2)
                        ]
                    )
                else:
                    await cleanup.observe_cancelled(
                        c.api_request, c.composition, intent, original, c.operation_id
                    )
            except OperationRefused:
                assert change is not None
    if change in {"active", "aged-out", "unavailable", "revoked-during-read"}:
        assert status_reads, "The intended provider observation fault was not exercised"
    assert not any(
        p in {"/launch", "/down", "/internal/nebius/hybrid-action"}
        for p in c.provider_calls[len(before) :]
    )
    async with c.connections.connect() as connection:
        state = await connection.fetchrow(
            "SELECT state,cleanup_required FROM harness_operations WHERE operation_id=$1",
            c.operation_id,
        )
        lease = await connection.fetchrow(
            "SELECT fence_token,closed_at FROM harness_operation_leases WHERE operation_id=$1",
            c.operation_id,
        )
        receipts = await connection.fetchval(
            "SELECT count(*) FROM harness_recovery_settlements WHERE operation_id=$1",
            c.operation_id,
        )
        if change in {None, "race", "down-failed", "down-cancelled", "aged-out"}:
            assert state["state"] == "cancelled", (
                state,
                await connection.fetch(
                    "SELECT event,detail FROM harness_execution_audit WHERE operation_id=$1 AND NOT allowed",
                    c.operation_id,
                ),
            )
            assert not state["cleanup_required"]
            assert lease["closed_at"] is not None and lease["fence_token"] > 1
            assert receipts == 1
            accounting = await connection.fetchval(
                "SELECT accounting FROM harness_recovery_settlements WHERE operation_id=$1",
                c.operation_id,
            )
            accounting = (
                json.loads(accounting) if isinstance(accounting, str) else accounting
            )
            assert accounting["budget"] == "retain"
            assert accounting["inventory_complete"] and accounting["may_mark_released"]
            assert accounting["release_permitted"] is False
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1",
                    c.operation_id,
                )
                == 2
            )
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM harness_approval_consumption WHERE operation_id=$1",
                    c.operation_id,
                )
                == 1
            )
            if change is None:
                assert cleanup.OwnerContext.consent.await_count <= 16
                print(
                    "owner cleanup metadata reads:",
                    cleanup.OwnerContext.consent.await_count,
                )
        else:
            assert state["state"] == "running"
            assert lease["closed_at"] is None
            assert receipts == 0
