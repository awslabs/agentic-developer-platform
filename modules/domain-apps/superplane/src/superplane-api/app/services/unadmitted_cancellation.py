"""Cancel a reserved domain intent that never reached native admission.

Caller holds the same workspace/deployment locks as admission. This records no
provider absence and releases no money. A missing registration alone is not proof:
all native admissions and domain effects must also be absent.
"""

import json

from sqlalchemy import text
from harness_jobs.admission import _admission_ownership

from app.models.event import Event
from app.services.provisioning import ProvisioningRefused


async def cancel(db, owner, intent, original, principal, operation_id):
    request = original.request
    if operation_id != request.idempotency_key or intent.status not in {
        "Pending",
        "CancelledBeforeDispatch",
    }:
        raise ProvisioningRefused(
            "unadmitted cancellation requires its original request ID"
        )
    allocation = request.parameters["allocation_id"]
    capacity = json.loads(request.parameters["execution_steps"])[0]["target"]
    async with owner.operation_connect() as connection:
        async with _admission_ownership(
            connection, intent.controller_approval_id, wait=False
        ) as acquired:
            if not acquired:
                raise ProvisioningRefused("original admission is still active")
            return await _cancel_locked(
                db, connection, intent, request, principal, allocation, capacity
            )


async def _cancel_locked(
    db, connection, intent, request, principal, allocation, capacity
):
    admission = await connection.fetchrow(
        "SELECT * FROM harness_admission_intent WHERE approval_id=$1",
        intent.controller_approval_id,
    )
    if admission is not None and (admission["org_id"], admission["workspace_id"]) != (
        principal.org_id,
        principal.workspace_id,
    ):
        raise ProvisioningRefused("original admission accounting scope differs")
    native = await connection.fetchval(
        "SELECT EXISTS(SELECT 1 FROM harness_operations WHERE org_id=$1 AND workspace_id=$2 "
        "AND (idempotency_key=$3 OR request_payload::jsonb->'parameters'->>'controller_deployment_id'=$4 "
        "OR request_payload::jsonb->'parameters'->>'allocation_id'=$5)) "
        "OR EXISTS(SELECT 1 FROM harness_approval_consumption WHERE approval_id=$6) "
        "OR EXISTS(SELECT 1 FROM harness_dispatch_outbox WHERE operation_id=$7) "
        "OR EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$5)",
        principal.org_id,
        principal.workspace_id,
        request.idempotency_key,
        str(intent.id),
        allocation,
        intent.controller_approval_id,
        admission["operation_id"] if admission else "",
    )
    effects = await db.scalar(
        text(
            "SELECT EXISTS(SELECT 1 FROM controller_deployment_operations WHERE deployment_id=:deployment) "
            "OR EXISTS(SELECT 1 FROM controller_provider_requests WHERE org_id=:org AND workspace_id=:workspace AND cluster_name=:capacity) "
            "OR EXISTS(SELECT 1 FROM controller_capacity WHERE org_id=:org AND workspace_id=:workspace AND cluster_name=:capacity) "
            "OR EXISTS(SELECT 1 FROM controller_workload_submissions WHERE org_id=:org AND workspace_id=:workspace AND allocation_id=:allocation) "
            "OR EXISTS(SELECT 1 FROM controller_execution_accounting WHERE org_id::text=:org AND workspace_id::text=:workspace AND observation::jsonb->>'allocation_id'=:allocation)"
        ),
        {
            "deployment": str(intent.id),
            "org": principal.org_id,
            "workspace": principal.workspace_id,
            "capacity": capacity,
            "allocation": allocation,
        },
    )
    if native or effects:
        raise ProvisioningRefused(
            "original admission or effects require native cancellation"
        )
    if intent.status != "CancelledBeforeDispatch":
        intent.status, intent.actual_replicas = "CancelledBeforeDispatch", 0
        db.add(
            Event(
                org_id=intent.org_id,
                principal=principal.subject,
                outcome="allowed",
                event_type="operation",
                action="cancelled_before_admission",
                resource_type="deployment",
                resource_id=intent.id,
                message="Original domain reservation cancelled before native admission",
                details_json=json.dumps(
                    {
                        "request_id": request.idempotency_key,
                        "allocation_id": allocation,
                        "native_admitted": False,
                        "provider_effects": False,
                        "admission_accounting_retained": admission is not None,
                    }
                ),
            )
        )
    await db.commit()
    return {
        "deployment_id": str(intent.id),
        "workspace_id": str(intent.workspace_id),
        "operation_id": None,
        "operation_state": None,
        "request_id": request.idempotency_key,
        "cancellation_requested": True,
        "status": intent.status,
        "cleanup_status": "not-required",
        "observed_cost_micros": None,
        "budget_released": False,
    }
