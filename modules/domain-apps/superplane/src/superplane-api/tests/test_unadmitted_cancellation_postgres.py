"""Lost admission replies keep money intact while unused domain reservations stop."""

# ruff: noqa: F811
import asyncio
from unittest.mock import AsyncMock

import pytest
from harness_jobs.admission import BudgetUnavailable, _admission_ownership
from sqlalchemy import select

from app.models.controller_execution import (
    ControllerProviderRequest,
    ControllerCapacity,
    ControllerExecutionAccounting,
)
from app.models.controller_workload_submission import ControllerWorkloadSubmission
from app.models.deployment import Deployment
from app.models.event import Event
from app.services import deployment_operations, workload_cancellation
from app.services.provisioning import (
    get_operation_facade,
    ProvisioningRefused,
    ProvisioningUnavailable,
)
from tests.test_workload_cancellation_postgres import (
    cancellable as cancellable,
    batch_workload as batch_workload,
    batch_runtime as batch_runtime,
    workload as workload,
    lifecycle as lifecycle,
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)
from tests.test_batch_deployment_postgres import create


@pytest.fixture
async def unadmitted(cancellable, monkeypatch):
    c = cancellable
    async with c.sessions.kw["bind"].begin() as connection:
        for model in (
            ControllerProviderRequest,
            ControllerCapacity,
            ControllerExecutionAccounting,
            ControllerWorkloadSubmission,
            Event,
        ):
            await connection.run_sync(
                lambda conn, model=model: model.__table__.create(conn, checkfirst=True)
            )
    broker = get_operation_facade()._service.ledger
    original = broker.reserve
    monkeypatch.setattr(
        broker,
        "reserve",
        AsyncMock(side_effect=BudgetUnavailable("lost original reserve reply")),
    )
    with pytest.raises(ProvisioningUnavailable):
        await create(c)
    monkeypatch.setattr(broker, "reserve", original)
    async with c.sessions() as db:
        c.intent = await db.scalar(
            select(Deployment).where(Deployment.workspace_id == c.workload_id)
        )
        c.original = deployment_operations.stored_preview(c.intent)
    return c


async def cancel(c):
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            return await workload_cancellation.cancel(
                c.api_request,
                db,
                c.org_id,
                c.workload_id,
                c.intent.id,
                c.original.request.idempotency_key,
                kind="batch",
            )


async def test_orphan_cancel_is_idempotent_and_preserves_pending_accounting(unadmitted):
    c = unadmitted
    first, second = await asyncio.gather(cancel(c), cancel(c))
    assert first == second
    assert first["status"] == "CancelledBeforeDispatch"
    assert first["operation_id"] is None and first["operation_state"] is None
    assert (
        first["cleanup_status"] == "not-required" and first["budget_released"] is False
    )
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_operations WHERE idempotency_key=$1",
                c.original.request.idempotency_key,
            )
            == 0
        )
        assert (
            await connection.fetchval(
                "SELECT stage FROM harness_admission_intent WHERE approval_id=$1",
                c.intent.controller_approval_id,
            )
            == "intended"
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM events WHERE resource_id=$1 AND action='cancelled_before_admission'",
                c.intent.id,
            )
            == 1
        )
    # A paused original request must not cross the cancellation after reacquiring
    # the normal admission locks, even though its old human approval still exists.
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            with pytest.raises(ProvisioningRefused, match="intent changed"):
                await deployment_operations.admit_controller_deployment(
                    c.composition,
                    db,
                    org_id=c.org_id,
                    workspace_id=c.workload_id,
                    preview=c.original,
                    approval_id=c.intent.controller_approval_id,
                    revision=c.batch_body.plan_revision,
                )


async def test_orphan_cancel_refuses_live_native_admission(unadmitted):
    c = unadmitted
    async with c.connections.connect() as connection:
        async with _admission_ownership(connection, c.intent.controller_approval_id):
            with pytest.raises(ProvisioningRefused, match="still active"):
                await cancel(c)
    async with c.sessions() as db:
        row = await db.get(Deployment, c.intent.id)
        assert row.status == "Pending"


async def test_missing_registration_cannot_hide_committed_admission(unadmitted):
    c = unadmitted
    await create(c)
    async with c.connections.connect() as connection:
        await connection.execute(
            "DELETE FROM controller_deployment_operations WHERE deployment_id=$1",
            str(c.intent.id),
        )
    with pytest.raises(ProvisioningRefused, match="require native cancellation"):
        await cancel(c)
    async with c.sessions() as db:
        row = await db.get(Deployment, c.intent.id)
        assert row.status == "Pending"
