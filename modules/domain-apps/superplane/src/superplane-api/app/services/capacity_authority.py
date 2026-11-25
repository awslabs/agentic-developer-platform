"""Resolve a native child from its persisted share and unchanged human parent."""

from datetime import UTC, datetime

from harness_jobs.approval import (
    ApprovalBinding,
    DerivedApprovalRecord,
    SpendEnvelope,
)
from harness_jobs.identity import decode_payload, encode_payload, payload_digest
from sqlalchemy import select

from app.models.capacity_request import CapacityAllocation, CapacityRequest
from app.models.operation_approval import OperationApproval
from app.services.operation_approvals import record_from_row
from app.services.provisioning import ProvisioningRefused


async def derived_approval_for(db, principal, request):
    """Return authority only for the exact committed, current child reservation.

    This is called after ordinary human approval lookup found no matching row.
    It does not reserve anything, manufacture a human decision or widen broker
    execution. Original-run admission and cloud consent remain in direct execution.
    """
    if request.parameters.get("registered_execution_mode") != "issue-agent":
        return None
    binding = ApprovalBinding.for_request(principal, request)
    child = await db.scalar(
        select(CapacityAllocation).where(
            CapacityAllocation.org_id == binding.org_id,
            CapacityAllocation.workspace_id == binding.workspace_id,
            CapacityAllocation.requester == binding.requester,
            CapacityAllocation.request_digest == binding.plan_digest,
        )
    )
    if (
        child is None
        or child.state not in {"reserved", "admitted"}
        or child.request_payload != encode_payload(request)
        or child.expires_at <= datetime.now(UTC)
    ):
        return None
    parent = await db.scalar(
        select(CapacityRequest).where(
            CapacityRequest.id == child.capacity_request_id,
            CapacityRequest.org_id == binding.org_id,
            CapacityRequest.workspace_id == binding.workspace_id,
            CapacityRequest.requester == binding.requester,
        )
    )
    if (
        parent is None
        or request.parameters.get("product_run_id") != parent.product_run_id
    ):
        return None
    human = await db.scalar(
        select(OperationApproval).where(
            OperationApproval.approval_id == parent.approval_id,
            OperationApproval.org_id == binding.org_id,
            OperationApproval.workspace_id == binding.workspace_id,
            OperationApproval.requester == binding.requester,
            OperationApproval.plan_digest == parent.plan_digest,
        )
    )
    if human is None or human.request_payload != parent.request_payload:
        return None
    parent_record = record_from_row(human)
    if parent_record is None:
        return None
    # Import locally: capacity_requests uses the existing authority adapter for
    # its human preview, while this adapter resolves only committed children.
    from app.services.capacity_requests import validate_parent

    try:
        await validate_parent(db, parent)
    except ProvisioningRefused:
        return None
    original = decode_payload(parent.request_payload)
    if payload_digest(original) != parent.plan_digest:
        return None
    return DerivedApprovalRecord(
        approval_id=child.id,
        binding=binding,
        envelope=SpendEnvelope(
            child.resource_units, child.runtime_seconds, child.cost_micros
        ),
        parent=parent_record,
        parent_request=original,
        expires_at=min(child.expires_at, parent.deadline, parent_record.expires_at),
        derived_by=parent.product_run_id,
    )
