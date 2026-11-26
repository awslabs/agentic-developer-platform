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


@pytest.mark.parametrize("retained", [False, True])
async def test_owner_cancellation_projects_capacity_cleanup(
    nebius_run, monkeypatch, retained
):
    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    c.launch_status = "FAILED"
    c.empty_launch = True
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
        await db.commit()
        parent_id, child_id = owner.id, allocation.id
    async with c.connections.connect() as db:
        await db.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
    if retained:
        c.cloud.exists = True
    before = list(c.provider_calls)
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
            assert response["cleanup_status"] == (
                "unconfirmed" if retained else "confirmed"
            )
            assert response["budget_released"] is False
            if not retained:
                again = await workload_cancellation.cancel(
                    c.api_request,
                    db,
                    c.org_id,
                    c.workload_id,
                    c.deployment_id,
                    c.operation_id,
                    kind="batch",
                )
                assert again["cleanup_status"] == "confirmed"
    assert not any(
        p in {"/launch", "/down", "/internal/nebius/hybrid-action"}
        for p in c.provider_calls[len(before) :]
    )
    async with c.sessions() as db:
        owner = await db.get(CapacityRequest, parent_id)
        allocation = await db.get(CapacityAllocation, child_id)
        assert allocation.state == ("admitted" if retained else "cleaned")
        assert bool(await db.get(CapacitySlot, "original-slot")) is retained
        assert owner.max_cost_micros == 1000 and owner.revoked
        assert allocation.cost_micros == 300
        assert (
            capacity_requests.aggregate(owner, [allocation])["remaining_cost_micros"]
            == 700
        )
