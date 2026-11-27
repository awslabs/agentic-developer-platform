"""Derived grants use real approval, grant and child rows without human rewrites.

The installed-profile validation boundary is injected here; the capacity service
tests own its rendering. Scope, durable lookup, current grants and expiry queries
use an isolated PostgreSQL schema, never a cloud account.
"""

import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest
from harness_jobs.approval import DerivedApprovalRecord, evaluate_approval
from harness_jobs.identity import OperationRequest, encode_payload, payload_digest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.adapters.operation_dispatch import OperationDispatcher
from app.database import Base
from app.models.capacity_request import CapacityAllocation, CapacityRequest
from app.models.operation_approval import OperationApproval
from app.models.operation_reauthorization import OperationReauthorization
from app.models.workspace_grant import WorkspaceGrantRecord
from app.services import capacity_requests, controller_deployments
from app.services.dispatch_recovery import DispatchRecoveryService
from app.services.operation_approvals import ApprovalDenied
from app.services.provisioning import ProvisioningRefused
from tests.test_operation_authority_postgres import (
    _approval_participants,
    authority as authority,  # noqa: F401
    installation_postgres_url as installation_postgres_url,  # noqa: F401
    postgres_available,
)

pytestmark = [] if os.environ.get("CI") else postgres_available


@pytest.fixture
async def capacity_authority(authority, monkeypatch):
    async with authority.engine.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all,
            tables=[
                CapacityRequest.__table__,
                CapacityAllocation.__table__,
                OperationReauthorization.__table__,
            ],
        )
    (
        org,
        workspace,
        requester,
        approver,
        principal,
        original,
        ticket,
    ) = await _approval_participants(authority)
    await authority.ask(org, approver, workspace)
    await authority.approvals.decide(ticket["approval_id"], "allowed-once")
    await authority.ask(org, requester, workspace)
    now = datetime.now(UTC)
    parent = CapacityRequest(
        id=str(uuid.uuid4()),
        org_id=str(org),
        workspace_id=str(workspace),
        requester=requester,
        product_run_id="original-issue-run",
        approval_id=ticket["approval_id"],
        request_payload=encode_payload(original),
        plan_digest=payload_digest(original),
        strategy_json="{}",
        deadline=now + timedelta(minutes=5),
        desired_nodes=2,
        max_cost_micros=100,
        revoked=False,
    )
    native = OperationRequest(
        "provision",
        str(uuid.uuid4()),
        {
            "registered_execution_mode": "issue-agent",
            "product_run_id": parent.product_run_id,
            "max_resource_units": "1",
            "max_runtime_seconds": "30",
            "max_cost_micros": "40",
        },
    )
    child = CapacityAllocation(
        id=str(uuid.uuid4()),
        capacity_request_id=parent.id,
        org_id=str(org),
        workspace_id=str(workspace),
        requester=requester,
        request_id=native.idempotency_key,
        request_digest=payload_digest(native),
        request_payload=encode_payload(native),
        body_json="{}",
        input_digest="a" * 64,
        profile_id="native",
        deployment_id=str(uuid.uuid4()),
        allocation_id=str(uuid.uuid4()),
        cluster_name="sp-" + uuid.uuid4().hex,
        nodes=1,
        cost_micros=40,
        resource_units=1,
        runtime_seconds=30,
        expires_at=now + timedelta(minutes=1),
        state="reserved",
    )
    sessions = async_sessionmaker(authority.engine, expire_on_commit=False)
    async with sessions() as db:
        db.add(parent)
        await db.flush()
        db.add(child)
        await db.commit()
    checked = []

    async def validate(db, current):
        checked.append(current.id)
        if current.revoked:
            raise ProvisioningRefused("parent withdrawn")
        return {}, {}, {}

    monkeypatch.setattr(capacity_requests, "validate_parent", validate)
    monkeypatch.setattr(controller_deployments, "async_session_factory", sessions)
    return SimpleNamespace(
        authority=authority,
        parent=parent,
        child=child,
        native=native,
        principal=principal,
        sessions=sessions,
        checked=checked,
        approver=approver,
    )


async def resolve(fixture):
    return await fixture.authority.resolver.approval_for(
        principal=fixture.principal, request=fixture.native
    )


async def test_direct_current_approval_resolves_committed_child_and_retains_parent(
    capacity_authority,
):
    fixture = capacity_authority
    context = await resolve(fixture)
    assert isinstance(context.record, DerivedApprovalRecord)
    assert context.record.approval_id == fixture.child.id
    assert context.record.parent.approval_id == fixture.parent.approval_id
    assert context.record.parent.decided_by == fixture.approver
    assert context.record.derived_by == fixture.parent.product_run_id
    assert fixture.checked == [fixture.parent.id]
    assert evaluate_approval(
        context.record,
        principal=fixture.principal,
        request=fixture.native,
        requested_envelope=context.requested_envelope,
        approver_statuses=context.approver_statuses,
        now=datetime.now(UTC),
    ).permitted
    await controller_deployments.require_current_approval(
        org_id=fixture.parent.org_id,
        workspace_id=fixture.parent.workspace_id,
        request=fixture.native,
        approval_id=fixture.child.id,
    )
    async with fixture.sessions() as db:
        rows = list((await db.scalars(select(OperationApproval))).all())
    assert len(rows) == 1
    assert rows[0].approval_id == fixture.parent.approval_id
    assert rows[0].decided_by == fixture.approver
    assert rows[0].request_payload == fixture.parent.request_payload


@pytest.mark.parametrize(
    "change",
    ["cleaned", "payload", "run", "parent-revoked", "parent-payload", "foreign-parent"],
)
async def test_persisted_child_or_parent_mismatch_cannot_resolve(
    capacity_authority, change
):
    fixture = capacity_authority
    async with fixture.sessions() as db:
        child = await db.get(CapacityAllocation, fixture.child.id)
        parent = await db.get(CapacityRequest, fixture.parent.id)
        if change == "cleaned":
            child.state = "cleaned"
        elif change == "payload":
            child.request_payload = "{}"
        elif change == "run":
            parent.product_run_id = "another-run"
        elif change == "parent-revoked":
            parent.revoked = True
        elif change == "parent-payload":
            parent.request_payload = "{}"
        else:
            parent.requester = "another-user"
        await db.commit()
    assert (await resolve(fixture)).record is None


@pytest.mark.parametrize(
    "change", ["approval-revoked", "approval-expired", "approver-revoked"]
)
async def test_direct_execution_rechecks_parent_decision_and_grant(
    capacity_authority, change
):
    fixture = capacity_authority
    async with fixture.sessions() as db:
        if change == "approver-revoked":
            row = await db.scalar(
                select(WorkspaceGrantRecord).where(
                    WorkspaceGrantRecord.principal == fixture.approver
                )
            )
            row.revoked_at = datetime.now(UTC)
        else:
            row = await db.get(OperationApproval, fixture.parent.approval_id)
            if change == "approval-revoked":
                row.revoked = True
            else:
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    with pytest.raises(ProvisioningRefused):
        await controller_deployments.require_current_approval(
            org_id=fixture.parent.org_id,
            workspace_id=fixture.parent.workspace_id,
            request=fixture.native,
            approval_id=fixture.child.id,
        )


async def test_current_profile_validation_refusal_is_not_an_outage(
    capacity_authority, monkeypatch
):
    async def changed(db, parent):
        raise ProvisioningRefused("installed profile changed")

    monkeypatch.setattr(capacity_requests, "validate_parent", changed)
    assert (await resolve(capacity_authority)).record is None


@pytest.mark.parametrize("limiter", ["child", "parent", "human"])
async def test_dispatch_expiry_reads_original_derived_deadline(
    capacity_authority, limiter
):
    fixture = capacity_authority
    now = datetime.now(UTC)
    earliest = now + timedelta(seconds=20)
    later = now + timedelta(minutes=10)
    async with fixture.sessions() as db:
        child = await db.get(CapacityAllocation, fixture.child.id)
        parent = await db.get(CapacityRequest, fixture.parent.id)
        human = await db.get(OperationApproval, fixture.parent.approval_id)
        child.expires_at = earliest if limiter == "child" else later
        parent.deadline = earliest if limiter == "parent" else later
        human.expires_at = earliest if limiter == "human" else later
        await db.commit()

    @asynccontextmanager
    async def connect():
        url = fixture.authority.engine.url.render_as_string(hide_password=False)
        db = await asyncpg.connect(
            url.replace("postgresql+asyncpg://", "postgresql://", 1),
            server_settings={"search_path": fixture.authority.schema},
        )
        try:
            yield db
        finally:
            await db.close()

    dispatcher = OperationDispatcher(connect, None)
    row = {
        "operation_id": str(uuid.uuid4()),
        "approval_id": fixture.child.id,
        "org_id": fixture.parent.org_id,
        "workspace_id": fixture.parent.workspace_id,
        "plan_digest": fixture.child.request_digest,
    }
    assert await dispatcher._approval_expiry(row) == earliest
    row["plan_digest"] = "f" * 64
    assert await dispatcher._approval_expiry(row) is None


async def test_derived_recovery_refuses_before_creating_another_human_ticket():
    service = object.__new__(DispatchRecoveryService)
    service.original = AsyncMock(
        return_value=(
            None,
            {
                "approved_by": "strategy-delegation:child",
            },
        )
    )
    # No sessions/composition installed: refuse before manufacturing a human row.
    with pytest.raises(ApprovalDenied, match="original issue execution"):
        await service.request("workspace", expected_version=1, idempotency_key="retry")
