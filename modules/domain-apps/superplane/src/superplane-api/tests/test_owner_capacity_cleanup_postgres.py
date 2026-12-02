"""Original owner cancellation releases proven capacity slots, never spend."""

# ruff: noqa: F811
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from harness_jobs.identity import encode_payload
from sqlalchemy import select

from app.models.capacity_request import (
    CapacityAllocation,
    CapacityRequest,
    CapacitySlot,
)
from app.models.controller_deployment import ControllerDeploymentOperation
from app.models.controller_workload_submission import ControllerWorkloadSubmission
from app.models.deployment import Deployment
from app.services import cancelled_execution_cleanup as cleanup
from app.services import (
    capacity_requests,
    deployment_operations,
    nebius_execution,
    workload_cancellation,
)
from tests.test_capacity_requests import child, parent
from tests.test_nebius_execution_postgres import (
    nebius_run as nebius_run,
    registered as registered,
    lifecycle as lifecycle,
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.mark.parametrize(
    "retained,before_provider,receipt_change",
    [
        (False, False, None),
        (True, False, None),
        (False, True, None),
        (True, True, None),
        (False, True, "foreign"),
        (False, True, "stale"),
    ],
)
async def test_owner_cancellation_projects_capacity_cleanup(
    nebius_run, monkeypatch, retained, before_provider, receipt_change
):
    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
        from app.models.operation_approval import OperationSettlementReceipt

        await connection.run_sync(
            lambda sync: OperationSettlementReceipt.__table__.create(
                sync, checkfirst=True
            )
        )
    c.launch_status = "FAILED"
    c.empty_launch = True
    if before_provider:
        from harness_jobs.leases import acquire
        from harness_jobs.outbox import DispatchOutbox

        class OriginalDelivery:
            async def deliver(self, envelope):
                async with c.connections.connect() as connection:
                    await acquire(
                        connection,
                        operation_id=envelope.operation_id,
                        holder="original-holder",
                        attempt_id=envelope.attempt_id,
                    )
                return True

        async with c.connections.connect() as connection:
            await DispatchOutbox().drain_once(
                connection,
                OriginalDelivery(),
                limit=1,
                operation_ids=(c.operation_id,),
            )
    else:
        await c.invoke("launch")
        await c.invoke("down")
    monkeypatch.setattr(cleanup, "async_session_factory", c.sessions)
    monkeypatch.setattr(workload_cancellation, "async_session_factory", c.sessions)
    monkeypatch.setattr(cleanup, "SkyPilot", nebius_execution.SkyPilot)
    monkeypatch.setattr(cleanup.OwnerContext, "consent", AsyncMock())
    async with c.sessions() as db:
        intent = await db.get(Deployment, c.deployment_id)
        original = deployment_operations.stored_preview(intent)
        registration = await db.scalar(
            select(ControllerDeploymentOperation).where(
                ControllerDeploymentOperation.operation_id == c.operation_id
            )
        )
        owner = parent()
        owner.org_id, owner.workspace_id, owner.requester = (
            str(c.org_id),
            str(c.workload_id),
            "requester",
        )
        owner.product_run_id = original.request.parameters["product_run_id"]
        owner.deadline = datetime.now(UTC) - timedelta(hours=1)
        owner.revoked = True
        allocation = child(owner, state="admitted", cost=300)
        allocation.id = intent.controller_approval_id
        allocation.deployment_id = str(intent.id)
        allocation.operation_id = c.operation_id
        allocation.allocation_id = registration.allocation_id
        allocation.request_id = registration.request_id
        allocation.request_digest = registration.plan_digest
        allocation.request_payload = encode_payload(original.request)
        db.add(owner)
        await db.flush()
        db.add(allocation)
        await db.flush()
        slot = CapacitySlot(
            key="original-slot",
            allocation_id=allocation.id,
            cluster_arn="original-cluster",
            gateway_instance_id="original-gateway",
            gateway_vpc_ip="10.0.0.5",
            node_tunnel_ip="10.8.0.5",
        )
        db.add(slot)
        other_parent = parent()
        other_child = child(other_parent, state="admitted")
        db.add(other_parent)
        await db.flush()
        db.add(other_child)
        await db.flush()
        db.add(
            CapacitySlot(
                key="other-owner-slot",
                allocation_id=other_child.id,
                cluster_arn="original-cluster",
                gateway_instance_id="original-gateway",
                gateway_vpc_ip="10.0.0.6",
                node_tunnel_ip="10.8.0.6",
            )
        )
        await db.commit()
        parent_id, child_id = owner.id, allocation.id
        slot_plan = {
            "hybrid": {
                "gateway": {"instance_id": slot.gateway_instance_id},
                "nodes": [
                    {
                        "gateway_vpc_ip": slot.gateway_vpc_ip,
                        "node_tunnel_ip": slot.node_tunnel_ip,
                    }
                ],
            }
        }
        from app.services.provisioning import ProvisioningRefused

        with pytest.raises(ProvisioningRefused, match="already reserved"):
            capacity_requests.available_slots(
                slot_plan, await capacity_requests.occupied_slots(c.api_request, db), 1
            )
    async with c.connections.connect() as db:
        await db.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
    if retained:
        if before_provider:
            import json

            cluster = json.loads(original.request.parameters["execution_steps"])[0][
                "target"
            ]
            async with c.connections.connect() as connection:
                await connection.execute(
                    "INSERT INTO controller_capacity VALUES($1,$2,$3,'pending')",
                    str(c.org_id),
                    str(c.workload_id),
                    cluster,
                )
        else:
            c.cloud.exists = True
    before = list(c.provider_calls)
    if receipt_change:
        import hashlib
        import json

        original_release = c.composition.ledger.release

        async def changed_receipt(**kwargs):
            receipt_id = await original_release(**kwargs)
            if not kwargs.get("unused_cancellation"):
                return receipt_id
            async with c.connections.connect() as connection:
                payload = json.loads(
                    await connection.fetchval(
                        "SELECT payload_json FROM operation_settlement_receipts WHERE receipt_id=$1",
                        receipt_id,
                    )
                )
                if receipt_change == "foreign":
                    payload["requester"] = "other-owner"
                else:
                    payload["source_fence"] += 1
                encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(encoded.encode()).hexdigest()
                changed_id = "unused-cancellation:" + digest
                await connection.execute(
                    "UPDATE operation_settlement_receipts SET receipt_id=$2,payload_json=$3,payload_digest=$4 WHERE receipt_id=$1",
                    receipt_id,
                    changed_id,
                    encoded,
                    digest,
                )
            return changed_id

        monkeypatch.setattr(c.composition.ledger, "release", changed_receipt)
    # No authenticated issue admission exists here: this is the existing human
    # cancellation path after the issue run and its parent deadline have ended.
    assert not getattr(c.api_request.state, "issue_admission", None)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            response = await workload_cancellation.cancel(
                c.api_request,
                db,
                c.org_id,
                c.workload_id,
                c.deployment_id,
                c.operation_id,
                kind="batch",
            )
            if before_provider and not retained:
                # Recovery releases the held claim; native cancellation then
                # closes it and the next replay settles the original hold.
                for attempt in range(2):
                    if receipt_change and attempt == 1:
                        with pytest.raises(
                            ProvisioningRefused, match="receipt changed"
                        ):
                            await workload_cancellation.cancel(
                                c.api_request,
                                db,
                                c.org_id,
                                c.workload_id,
                                c.deployment_id,
                                c.operation_id,
                                kind="batch",
                            )
                        await db.rollback()
                        break
                    response = await workload_cancellation.cancel(
                        c.api_request,
                        db,
                        c.org_id,
                        c.workload_id,
                        c.deployment_id,
                        c.operation_id,
                        kind="batch",
                    )
            assert response["cleanup_status"] == (
                "unconfirmed"
                if retained or receipt_change
                else "not-required"
                if before_provider
                else "confirmed"
            )
            assert response["budget_released"] is bool(
                before_provider and not retained and not receipt_change
            )
            if not retained and not receipt_change:
                again = await workload_cancellation.cancel(
                    c.api_request,
                    db,
                    c.org_id,
                    c.workload_id,
                    c.deployment_id,
                    c.operation_id,
                    kind="batch",
                )
                assert again["cleanup_status"] == (
                    "not-required" if before_provider else "confirmed"
                )
    assert not any(
        p in {"/launch", "/down", "/internal/nebius/hybrid-action"}
        for p in c.provider_calls[len(before) :]
    )
    async with c.sessions() as db:
        owner = await db.get(CapacityRequest, parent_id)
        allocation = await db.get(CapacityAllocation, child_id)
        assert allocation.state == (
            "admitted" if retained or receipt_change else "cleaned"
        )
        assert bool(await db.get(CapacitySlot, "original-slot")) is bool(
            retained or receipt_change
        )
        assert await db.get(CapacitySlot, "other-owner-slot") is not None
        assert owner.max_cost_micros == 1000 and owner.revoked
        assert allocation.cost_micros == 300
        if not retained and not receipt_change:
            assert (
                capacity_requests.available_slots(
                    slot_plan,
                    await capacity_requests.occupied_slots(c.api_request, db),
                    1,
                )
                == slot_plan["hybrid"]["nodes"]
            )
        if before_provider and not retained:
            from app.models.controller_execution import ControllerExecutionAccounting

            assert await db.get(ControllerExecutionAccounting, c.operation_id) is None
        assert (
            capacity_requests.aggregate(owner, [allocation])["remaining_cost_micros"]
            == 700
        )
