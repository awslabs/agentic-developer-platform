"""Real admission, cancellation fencing, budget and quota; remote CI only."""

# ruff: noqa: F811
import asyncio
import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from harness_jobs.execution import CancellationPending, ProviderCallRefused
from harness_jobs.leases import LeaseRefused, acquire
from sqlalchemy import select

from app.models.workspace_grant import WorkspaceGrantRecord
from app.models.workspace import Workspace
from app.routers import proxy
from app.schemas.proxy import CancelWorkloadRequest
from app.services import workload_cancellation
from app.services.provisioning import ProvisioningRefused, ProvisioningUnavailable
from app.services.quota import count_workspace_deployment_gpus
from tests.test_batch_deployment_postgres import (
    batch_workload as batch_workload,
    batch_runtime as batch_runtime,
    create,
)
from tests.test_controller_deployment_postgres import workload as workload
from tests.test_lifecycle_api_postgres import lifecycle as lifecycle
from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
    postgres_available,
)

pytestmark = [] if os.environ.get("CI") else postgres_available


@pytest.fixture
async def cancellable(batch_workload, ledger, monkeypatch):  # noqa: F811
    c = batch_workload
    c.composition.ledger = ledger[0]
    monkeypatch.setattr(workload_cancellation, "async_session_factory", c.sessions)
    return c


async def cancel(c, created, **changes):
    values = {
        "workspace_id": c.workload_id,
        "job_id": created["job_id"],
        "body": CancelWorkloadRequest(operation_id=created["operation_id"]),
        "request": c.api_request,
        "org_id": c.org_id,
    }
    values.update(changes)
    with c.actor(workspace_id=values["workspace_id"]):
        async with c.sessions() as db:
            return await proxy.cancel_batch(**values, db=db)


async def test_queued_cancel_withdraws_original_outbox_and_releases_both_holds(
    cancellable,
):
    c = cancellable
    created = await create(c)
    c.policy_path.unlink()
    a, b = await asyncio.wait_for(
        asyncio.gather(cancel(c, created), cancel(c, created)), 10
    )
    assert a == b
    assert a["cancellation_requested"] and a["operation_state"] == "cancelled"
    assert (
        a["status"] == "CancelledBeforeDispatch"
        and a["cleanup_status"] == "not-required"
    )
    assert a["observed_cost_micros"] is None
    replay = await create(c)
    assert replay["operation_id"] == created["operation_id"]
    assert replay["status"] == "CancelledBeforeDispatch"
    async with c.sessions() as db:
        assert await count_workspace_deployment_gpus(c.workload_id, db) == 0
    async with c.connections.connect() as conn:
        assert await conn.fetchval("SELECT count(*) FROM harness_dispatch_outbox") == 0
        assert (
            await conn.fetchval("SELECT count(*) FROM harness_provider_call_intent")
            == 0
        )
        assert await conn.fetchval("SELECT count(*) FROM harness_operations") == 1
        assert (
            await conn.fetchval("SELECT state FROM operation_budget_reservations")
            == "released"
        )
        row = await conn.fetchrow("SELECT * FROM harness_operations")
        with pytest.raises(LeaseRefused):
            await acquire(
                conn,
                operation_id=row["operation_id"],
                holder="late-worker",
                attempt_id=row["attempt_id"],
            )


async def test_lost_release_ack_is_recovered_without_reopening_dispatch(
    cancellable, monkeypatch
):
    c = cancellable
    created = await create(c)
    release = c.composition.ledger.release

    async def lose_ack(**kwargs):
        await release(**kwargs)
        raise ProvisioningUnavailable("lost release acknowledgement")

    monkeypatch.setattr(c.composition.ledger, "release", lose_ack)
    with pytest.raises(ProvisioningUnavailable):
        await cancel(c, created)
    async with c.sessions() as db:
        assert await count_workspace_deployment_gpus(c.workload_id, db) == 1
    monkeypatch.setattr(c.composition.ledger, "release", release)
    assert (await cancel(c, created))["cleanup_status"] == "not-required"
    async with c.sessions() as db:
        assert await count_workspace_deployment_gpus(c.workload_id, db) == 0


@pytest.mark.parametrize("change", ["workspace", "job", "operation", "revoked"])
async def test_wrong_identity_or_revoked_grant_cannot_cancel(cancellable, change):
    c = cancellable
    created = await create(c)
    changes = {}
    if change == "workspace":
        changes["workspace_id"] = uuid.uuid4()
    elif change == "job":
        changes["job_id"] = uuid.uuid4()
    elif change == "operation":
        changes["body"] = CancelWorkloadRequest(operation_id="foreign-operation")
    else:
        async with c.sessions() as db:
            row = await db.scalar(
                select(WorkspaceGrantRecord).where(
                    WorkspaceGrantRecord.workspace_id == c.workload_id,
                    WorkspaceGrantRecord.principal == "requester",
                )
            )
            row.revoked_at = datetime.now(UTC)
            await db.commit()
    with pytest.raises(ProvisioningRefused):
        await cancel(c, created, **changes)
    async with c.connections.connect() as conn:
        assert (
            await conn.fetchval("SELECT cancel_requested_at FROM harness_operations")
            is None
        )
        assert (
            await conn.fetchval("SELECT state FROM operation_budget_reservations")
            == "confirmed"
        )


async def test_held_cancel_blocks_new_provider_steps_and_retains_quota(
    cancellable, batch_runtime
):
    c = cancellable
    created = await create(c)
    worker = await batch_runtime.publish(SimpleNamespace(**created))
    cancelled = await cancel(c, created)
    assert cancelled["cancellation_requested"]
    assert cancelled["cleanup_status"] == "unconfirmed"
    with pytest.raises(ProviderCallRefused, match="Cancelled or terminal"):
        await batch_runtime.execute(worker)
    assert batch_runtime.cloud.launches == 0 and not batch_runtime.kube.stored
    async with c.sessions() as db:
        assert await count_workspace_deployment_gpus(c.workload_id, db) == 1
    async with c.connections.connect() as conn:
        assert (
            await conn.fetchval("SELECT state FROM operation_budget_reservations")
            == "confirmed"
        )


async def test_completed_workload_is_not_retroactively_cancelled(
    cancellable, batch_runtime
):
    c = cancellable
    created = await create(c)
    worker = await batch_runtime.publish(SimpleNamespace(**created))
    await batch_runtime.execute(worker)
    result = await cancel(c, created)
    assert result["operation_state"] == "succeeded"
    assert (
        not result["cancellation_requested"]
        and result["cleanup_status"] == "unconfirmed"
    )
    assert batch_runtime.cloud.launches == 1 and batch_runtime.kube.stored
    async with c.sessions() as db:
        assert await count_workspace_deployment_gpus(c.workload_id, db) == 1


async def test_suspended_workspace_can_cancel_without_spend_permission(cancellable):
    c = cancellable
    created = await create(c)
    async with c.sessions() as db:
        workspace = await db.get(Workspace, c.workload_id)
        workspace.status = "Suspended"
        grant = await db.scalar(
            select(WorkspaceGrantRecord).where(
                WorkspaceGrantRecord.workspace_id == c.workload_id,
                WorkspaceGrantRecord.principal == "requester",
            )
        )
        grant.permissions = "workspace:read workspace:provision"
        await db.commit()
    assert (await cancel(c, created))["status"] == "CancelledBeforeDispatch"


async def test_cancel_during_provider_reply_keeps_original_effect_and_quota(
    cancellable, batch_runtime, monkeypatch
):
    c = cancellable
    created = await create(c)
    worker = await batch_runtime.publish(SimpleNamespace(**created))
    provider = worker.server._provider_call
    returned, release = asyncio.Event(), asyncio.Event()

    async def delayed_reply(call):
        result = await provider(call)
        returned.set()
        await release.wait()
        return result

    monkeypatch.setattr(worker.server, "_provider_call", delayed_reply)
    running = asyncio.create_task(batch_runtime.execute(worker))
    try:
        await asyncio.wait_for(returned.wait(), 10)
        result = await cancel(c, created)
        assert (
            result["cancellation_requested"]
            and result["cleanup_status"] == "unconfirmed"
        )
    finally:
        release.set()
    with pytest.raises(CancellationPending):
        await asyncio.wait_for(running, 10)
    assert batch_runtime.cloud.launches == 1
    async with c.connections.connect() as conn:
        calls = await conn.fetch(
            "SELECT provider_ref FROM harness_provider_call_intent"
        )
        assert len(calls) == 1 and calls[0]["provider_ref"]
        assert (
            await conn.fetchval("SELECT count(*) FROM harness_allocation_resource") > 0
        )
    async with c.sessions() as db:
        assert await count_workspace_deployment_gpus(c.workload_id, db) == 1


async def test_delivered_but_unheld_cancellation_does_not_release_quota(cancellable):
    from app.adapters.operation_dispatch import OperationDispatcher
    from app.operation_activation import expected_lifecycle_binding
    from tests.test_operation_dispatch_postgres import GatewayTransport

    c = cancellable
    created = await create(c)
    gateway = GatewayTransport(expected_lifecycle_binding(), adp_org_id="adp-test")
    dispatcher = OperationDispatcher(
        c.connections.connect, gateway, domain_connect=c.connections.connect
    )
    assert (await dispatcher.drain_once()).delivered == 1
    result = await cancel(c, created)
    assert (
        result["cancellation_requested"] and result["cleanup_status"] == "unconfirmed"
    )
    assert result["status"] != "CancelledBeforeDispatch"
    async with c.sessions() as db:
        assert await count_workspace_deployment_gpus(c.workload_id, db) == 1
    async with c.connections.connect() as conn:
        assert (
            await conn.fetchval("SELECT state FROM operation_budget_reservations")
            == "retained"
        )


async def test_serving_uses_same_cancellation_and_rejects_a_batch_identity(cancellable):
    from tests.test_controller_deployment_postgres import api_create

    c = cancellable
    created = await api_create(c)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            with pytest.raises(ProvisioningRefused):
                await proxy.cancel_batch(
                    c.workload_id,
                    created.deployment_id,
                    CancelWorkloadRequest(operation_id=created.operation_id),
                    c.api_request,
                    c.org_id,
                    db,
                )
        async with c.sessions() as db:
            result = await proxy.cancel_deployment(
                c.workload_id,
                created.deployment_id,
                CancelWorkloadRequest(operation_id=created.operation_id),
                c.api_request,
                c.org_id,
                db,
            )
            assert result["status"] == "CancelledBeforeDispatch"
        async with c.sessions() as db:
            assert await count_workspace_deployment_gpus(c.workload_id, db) == 0


@pytest.fixture
async def recovered_unused(cancellable, batch_runtime):
    """Use native cancellation/recovery to reproduce the old unheld close."""
    from harness_jobs.identity import ResolvedPrincipal
    from harness_jobs.recovery import sweep_scoped_expired_leases
    from unittest.mock import AsyncMock
    from app.models.operation_approval import OperationSettlementReceipt
    from app.models.capacity_request import (
        CapacityRequest,
        CapacityAllocation,
        CapacitySlot,
    )

    c = cancellable
    async with c.sessions() as db:
        connection = await db.connection()
        await connection.run_sync(OperationSettlementReceipt.__table__.create)
        for model in (CapacityRequest, CapacityAllocation, CapacitySlot):
            await connection.run_sync(model.__table__.create)
        await db.commit()
    created = await create(c)
    await batch_runtime.publish(SimpleNamespace(**created))
    await cancel(c, created)
    async with c.connections.connect() as conn:
        await conn.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second',"
            "runtime_deadline=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            created["operation_id"],
        )
        report = await sweep_scoped_expired_leases(
            conn,
            principal=ResolvedPrincipal(
                str(c.org_id),
                str(c.workload_id),
                "fixture-recovery",
                frozenset({"workspace:recover"}),
            ),
            candidates=frozenset({created["operation_id"]}),
            observe_call=AsyncMock(
                side_effect=AssertionError("no provider calls expected")
            ),
            prepare_settlement=AsyncMock(return_value=True),
        )
        assert report.results[0].action == "cancellation_ready"
    # This native unheld cancellation closes the lease, but its historically
    # claimed dispatch conservatively leaves the original reservation retained.
    stopped = await cancel(c, created)
    assert stopped["operation_state"] == "cancelled"
    async with c.connections.connect() as conn:
        closed = dict(
            await conn.fetchrow(
                "SELECT * FROM harness_operation_leases WHERE operation_id=$1",
                created["operation_id"],
            )
        )
        assert closed["closed_at"] and closed["holder"] is None
        assert closed["closed_holder"] is closed["closed_attempt_id"] is None
        assert (
            await conn.fetchval("SELECT state FROM operation_budget_reservations")
            == "retained"
        )
    return c, created, closed


async def test_closed_no_call_cancellation_releases_exact_original_hold_once(
    recovered_unused,
):
    c, created, closed = recovered_unused
    results = await asyncio.wait_for(
        asyncio.gather(cancel(c, created), cancel(c, created)), 10
    )
    assert results[0] == results[1]
    assert results[0]["budget_released"] is True
    assert results[0]["status"] == "Failed"
    assert results[0]["cleanup_status"] == "not-required"
    assert results[0]["observed_cost_micros"] is None
    assert await cancel(c, created) == results[0]
    async with c.connections.connect() as conn:
        assert (
            await conn.fetchval("SELECT state FROM operation_budget_reservations")
            == "released"
        )
        assert (
            await conn.fetchval(
                "SELECT reservation_state FROM harness_approval_consumption"
            )
            == "released"
        )
        assert (
            await conn.fetchval("SELECT count(*) FROM operation_settlement_receipts")
            == 1
        )
        assert (
            await conn.fetchval("SELECT count(*) FROM harness_recovery_settlements")
            == 0
        )
        assert (
            dict(
                await conn.fetchrow(
                    "SELECT * FROM harness_operation_leases WHERE operation_id=$1",
                    created["operation_id"],
                )
            )
            == closed
        )
        payload = await conn.fetchval(
            "SELECT payload_json FROM operation_settlement_receipts"
        )
        import json

        proof = json.loads(payload)
        assert proof["kind"] == "recovered-cancellation-before-provider"
        assert "claim" not in proof and "inventory_complete" not in proof


async def test_unused_release_lost_shared_ack_replays_committed_domain_receipt(
    recovered_unused, monkeypatch
):
    from app.adapters import unused_cancellation_settlement as settlement

    c, created, closed = recovered_unused
    record = settlement._record_reservation_state

    async def lose_ack(*args, **kwargs):
        raise RuntimeError("fixture lost shared acknowledgement")

    monkeypatch.setattr(settlement, "_record_reservation_state", lose_ack)
    with pytest.raises(ProvisioningUnavailable):
        await cancel(c, created)
    async with c.connections.connect() as conn:
        assert (
            await conn.fetchval("SELECT state FROM operation_budget_reservations")
            == "released"
        )
        assert (
            await conn.fetchval(
                "SELECT reservation_state FROM harness_approval_consumption"
            )
            == "retained"
        )
        receipt = await conn.fetchval(
            "SELECT receipt_id FROM operation_settlement_receipts"
        )
    monkeypatch.setattr(settlement, "_record_reservation_state", record)
    assert (await cancel(c, created))["budget_released"] is True
    async with c.connections.connect() as conn:
        assert (
            await conn.fetchval(
                "SELECT reservation_state FROM harness_approval_consumption"
            )
            == "released"
        )
        assert (
            await conn.fetchval("SELECT receipt_id FROM operation_settlement_receipts")
            == receipt
        )
        assert (
            await conn.fetchval("SELECT count(*) FROM operation_settlement_receipts")
            == 1
        )


@pytest.fixture
async def unused_release_arguments(recovered_unused):
    from harness_jobs.admission import Reservation
    from harness_jobs.identity import ResolvedPrincipal, decode_payload
    from app.adapters.unused_cancellation_settlement import UnusedCancellation

    c, created, closed = recovered_unused
    async with c.connections.connect() as conn:
        row = await conn.fetchrow(
            "SELECT o.*,c.reservation_id FROM harness_operations o "
            "JOIN harness_approval_consumption c USING(operation_id)"
        )
    request = decode_payload(row["request_payload"])
    return SimpleNamespace(
        c=c,
        created=created,
        row=row,
        parameters=request.parameters,
        reservation=Reservation(
            row["reservation_id"], row["job_id"], row["attempt_id"]
        ),
        proof=UnusedCancellation(
            ResolvedPrincipal(
                str(c.org_id),
                str(c.workload_id),
                "requester",
                frozenset({"workspace:provision"}),
            ),
            created["operation_id"],
            str(created["job_id"]),
            closed["fence_token"],
        ),
    )


@pytest.mark.parametrize(
    "change",
    [
        "generic-release",
        "requester",
        "fence",
        "boolean-fence",
        "reservation",
        "deployment",
        "active-lease",
        "limits",
        "native-call",
        "allocation-resource",
        "provider-request",
        "capacity",
        "workload",
        "missing-native-recovery",
        "plan-digest",
    ],
)
async def test_unused_release_refuses_each_changed_authority_or_effect(
    unused_release_arguments, change
):
    import json
    from dataclasses import replace
    from harness_jobs.admission import BudgetDenied

    a = unused_release_arguments
    reservation, proof = a.reservation, a.proof
    if change == "requester":
        proof = replace(
            proof, principal=replace(proof.principal, subject="another-user")
        )
    elif change == "fence":
        proof = replace(proof, expected_fence=proof.expected_fence + 1)
    elif change == "boolean-fence":
        proof = replace(proof, expected_fence=True)
    elif change == "reservation":
        reservation = replace(reservation, reservation_id="another-reservation")
    elif change == "deployment":
        proof = replace(proof, deployment_id=str(uuid.uuid4()))
    async with a.c.connections.connect() as conn:
        if change == "active-lease":
            await conn.execute("UPDATE harness_operation_leases SET closed_at=NULL")
        elif change == "limits":
            await conn.execute(
                "UPDATE harness_approval_consumption SET max_runtime_seconds=max_runtime_seconds+1"
            )
        elif change == "plan-digest":
            await conn.execute(
                "UPDATE harness_approval_consumption SET plan_digest=$1", "0" * 64
            )
        elif change == "missing-native-recovery":
            await conn.execute(
                "DELETE FROM harness_execution_audit WHERE event LIKE 'recovery.%'"
            )
        elif change == "native-call":
            await conn.execute(
                "INSERT INTO harness_provider_call_intent(idempotency_key,operation_id,org_id,"
                "workspace_id,job_id,attempt_id,fence_token,provider,operation_kind,target,stage) "
                "VALUES('fixture-call',$1,$2,$3,$4,$5,$6,'aws','launch','fixture-target','intended')",
                proof.operation_id,
                proof.principal.org_id,
                proof.principal.workspace_id,
                reservation.job_id,
                reservation.attempt_id,
                proof.expected_fence,
            )
        elif change == "allocation-resource":
            await conn.execute(
                "INSERT INTO harness_allocation_resource(org_id,workspace_id,allocation_id,resource_id,"
                "operation_id,provider,provider_reference,kind,attempt_id,fence_token) "
                "VALUES($1,$2,$3,'fixture-resource',$4,'aws','fixture-reference','compute',$5,$6)",
                proof.principal.org_id,
                proof.principal.workspace_id,
                a.parameters["allocation_id"],
                proof.operation_id,
                reservation.attempt_id,
                proof.expected_fence,
            )
        elif change == "provider-request":
            await conn.execute(
                "INSERT INTO controller_provider_requests(idempotency_key,operation_id) VALUES('fixture',$1)",
                proof.operation_id,
            )
        elif change == "capacity":
            await conn.execute(
                "INSERT INTO controller_capacity(org_id,workspace_id,cluster_name,state) VALUES($1,$2,$3,'pending')",
                proof.principal.org_id,
                proof.principal.workspace_id,
                json.loads(a.parameters["execution_steps"])[0]["target"],
            )
        elif change == "workload":
            await conn.execute(
                "INSERT INTO controller_workload_submissions(operation_id,kind,namespace,name,org_id,"
                "workspace_id,allocation_id,plan_digest,step_key,attempt_id,fence_token,body,body_sha256) "
                "VALUES($1,'Job','fixture','fixture',$2,$3,$4,$5,'fixture',$6,$7,'{}',$8)",
                proof.operation_id,
                proof.principal.org_id,
                proof.principal.workspace_id,
                a.parameters["allocation_id"],
                a.row["plan_digest"],
                reservation.attempt_id,
                proof.expected_fence,
                "0" * 64,
            )
    kwargs = {} if change == "generic-release" else {"unused_cancellation": proof}
    with pytest.raises(BudgetDenied):
        await a.c.composition.ledger.release(
            reservation=reservation, reason="fixture cancellation", **kwargs
        )
    async with a.c.connections.connect() as conn:
        assert (
            await conn.fetchval("SELECT state FROM operation_budget_reservations")
            == "retained"
        )
        assert (
            await conn.fetchval(
                "SELECT reservation_state FROM harness_approval_consumption"
            )
            == "retained"
        )
        assert (
            await conn.fetchval("SELECT count(*) FROM operation_settlement_receipts")
            == 0
        )


async def test_unused_release_rejects_changed_receipt_digest(unused_release_arguments):
    from harness_jobs.admission import BudgetDenied

    a = unused_release_arguments
    await a.c.composition.ledger.release(
        reservation=a.reservation,
        reason="fixture cancellation",
        unused_cancellation=a.proof,
    )
    async with a.c.connections.connect() as conn:
        await conn.execute(
            "UPDATE operation_settlement_receipts SET payload_digest=$1", "0" * 64
        )
    with pytest.raises(BudgetDenied, match="receipt changed"):
        await a.c.composition.ledger.release(
            reservation=a.reservation,
            reason="fixture replay",
            unused_cancellation=a.proof,
        )
