"""Cancel an original workload operation through shared fencing and accounting.

Cancellation grants no provider execution authority. A never-acquired operation
can release unused accounting. An original recovered no-call cancellation can
mark its deployment failed to start without asserting inventory or cost settlement.
"""

import json
import logging

from harness_jobs.identity import OperationRefused, decode_payload, payload_digest
from harness_jobs.recovery import request_cancellation, settle_unheld_cancellation
from sqlalchemy import select, text

from app.adapters.harness_operation_facade import _translate
from app.adapters.operation_authority_source import GrantBackedAuthority
from app.database import async_session_factory
from app.models.controller_deployment import ControllerDeploymentOperation
from app.models.operation_budget import OperationBudgetReservation
from app.models.workspace import Workspace
from app.services import deployment_operations
from app.services.provisioning import ProvisioningRefused, ProvisioningUnavailable


async def cancel(
    request, db, org_id, workspace_id, deployment_id, operation_id, *, kind
):
    owner = deployment_operations.composition(request)
    unused_proof = None
    unused_receipt = None
    if getattr(owner, "ledger", None) is None:
        raise ProvisioningUnavailable("workload cancellation accounting is unavailable")
    principal = await GrantBackedAuthority(async_session_factory).resolve(
        org_id=str(org_id),
        workspace_id=str(workspace_id),
        permission="workspace:provision",
    )
    if principal is None:
        raise ProvisioningRefused("workload cancellation authority refused")
    # Use the same workspace -> deployment lock order as admission and teardown.
    # No provider access is needed, including when the installed profile is gone.
    workspace = await db.scalar(
        select(Workspace)
        .where(Workspace.id == workspace_id, Workspace.org_id == org_id)
        .with_for_update()
    )
    if workspace is None:
        raise ProvisioningRefused("workload workspace is unavailable")
    intent = await deployment_operations.intent_for(
        db, org_id, workspace_id, deployment_id, for_update=True, workload_kind=kind
    )
    original = deployment_operations.stored_preview(intent)
    # Cancelling the bound original operation cannot retarget it. Permit this
    # even after suspension or target/profile removal; no provider call is made.
    registration = await db.scalar(
        select(ControllerDeploymentOperation).where(
            ControllerDeploymentOperation.deployment_id == str(deployment_id),
            ControllerDeploymentOperation.org_id == str(org_id),
            ControllerDeploymentOperation.workspace_id == str(workspace_id),
            ControllerDeploymentOperation.operation_id == operation_id,
            ControllerDeploymentOperation.action == "provision",
        )
    )
    if registration is None:
        from app.services.unadmitted_cancellation import cancel as cancel_unadmitted

        return await cancel_unadmitted(
            db, owner, intent, original, principal, operation_id
        )
    if (
        registration is None
        or registration.allocation_id != original.request.parameters["allocation_id"]
        or registration.request_id != original.request.idempotency_key
    ):
        raise ProvisioningRefused("original workload operation is unavailable")
    async with owner.operation_connect() as connection:
        row = await connection.fetchrow(
            "SELECT request_payload,plan_digest FROM harness_operations WHERE operation_id=$1 "
            "AND org_id=$2 AND workspace_id=$3",
            operation_id,
            str(org_id),
            str(workspace_id),
        )
        if (
            row is None
            or row["plan_digest"] != registration.plan_digest
            or row["plan_digest"] != payload_digest(original.request)
            or decode_payload(row["request_payload"]) != original.request
        ):
            raise ProvisioningRefused("original workload operation binding changed")
        recovered_unused = await connection.fetchrow(
            "SELECT c.reservation_id,o.job_id,o.attempt_id,l.fence_token "
            "FROM harness_operations o JOIN harness_operation_leases l USING(operation_id) "
            "JOIN harness_approval_consumption c USING(operation_id) "
            "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3 "
            "AND c.org_id=o.org_id AND c.workspace_id=o.workspace_id AND c.requester=$4 "
            "AND l.org_id=o.org_id AND l.workspace_id=o.workspace_id "
            "AND o.state='cancelled' AND o.cancel_requested_at IS NOT NULL AND NOT o.cleanup_required "
            "AND l.closed_at IS NOT NULL AND l.holder IS NULL AND l.fence_token>0 "
            "AND c.reservation_state IN ('retained','released') "
            "AND NOT EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=$1) "
            "AND NOT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$2 "
            "AND workspace_id=$3 AND allocation_id=$5) "
            "AND EXISTS(SELECT 1 FROM harness_execution_audit a WHERE a.operation_id=$1 "
            "AND a.org_id=$2 AND a.workspace_id=$3 AND a.fence_token=l.fence_token "
            "AND a.event IN ('recovery.cancellation_ready','recovery.retry') AND a.allowed)",
            operation_id,
            str(org_id),
            str(workspace_id),
            principal.subject,
            registration.allocation_id,
        )
        try:
            if recovered_unused is None:
                await request_cancellation(
                    connection, operation_id=operation_id, principal=principal
                )
                # This call commits its fence/withdrawal before touching the budget ledger.
                # Never wrap it in a domain-owned shared-store transaction.
                await settle_unheld_cancellation(
                    connection,
                    owner.ledger,
                    operation_id=operation_id,
                    principal=principal,
                    reason="authenticated workload cancellation",
                )
        except Exception as error:
            raise _translate(error) from error
        unused = await connection.fetchrow(
            "SELECT a.reservation_id,o.org_id,o.workspace_id,o.job_id,o.attempt_id "
            "FROM harness_operations o "
            "JOIN harness_operation_leases l USING(operation_id) "
            "JOIN harness_approval_consumption a USING(operation_id) "
            "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3 "
            "AND o.plan_digest=$4 AND o.state='cancelled' AND o.cancel_requested_at IS NOT NULL "
            "AND l.org_id=o.org_id AND l.workspace_id=o.workspace_id "
            "AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id AND a.plan_digest=o.plan_digest "
            "AND NOT o.cleanup_required AND l.closed_at IS NOT NULL AND l.fence_token=0 "
            "AND l.holder IS NULL AND a.reservation_state='released' "
            "AND NOT EXISTS(SELECT 1 FROM harness_dispatch_outbox WHERE operation_id=o.operation_id) "
            "AND NOT EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=o.operation_id) "
            "AND NOT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$2 "
            "AND workspace_id=$3 AND allocation_id=$5)",
            operation_id,
            str(org_id),
            str(workspace_id),
            registration.plan_digest,
            registration.allocation_id,
        )
        state = await connection.fetchrow(
            "SELECT state,cancel_requested_at IS NOT NULL AS requested FROM harness_operations "
            "WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3",
            operation_id,
            str(org_id),
            str(workspace_id),
        )
        stopped = await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_operations o "
            "JOIN harness_operation_leases l USING(operation_id) "
            "JOIN harness_execution_audit a ON a.operation_id=o.operation_id "
            "AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id "
            "AND a.fence_token=l.fence_token "
            "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3 "
            "AND o.plan_digest=$4 AND o.state='cancelled' "
            "AND o.cancel_requested_at IS NOT NULL AND NOT o.cleanup_required "
            "AND l.org_id=o.org_id AND l.workspace_id=o.workspace_id "
            "AND l.closed_at IS NOT NULL AND l.holder IS NULL AND l.fence_token>0 "
            "AND a.event IN ('recovery.cancellation_ready','recovery.retry') AND a.allowed "
            "AND NOT EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=$1) "
            "AND NOT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$2 "
            "AND workspace_id=$3 AND allocation_id=$5))",
            operation_id,
            str(org_id),
            str(workspace_id),
            registration.plan_digest,
            registration.allocation_id,
        )
    if unused is not None:
        # The budget owner uses the domain connection; shared operation credentials
        # must never gain access to domain tables just to classify cancellation.
        released = await db.scalar(
            select(OperationBudgetReservation.reservation_id).where(
                *(
                    getattr(OperationBudgetReservation, key) == unused[key]
                    for key in (
                        "reservation_id",
                        "org_id",
                        "workspace_id",
                        "job_id",
                        "attempt_id",
                    )
                ),
                OperationBudgetReservation.state == "released",
            )
        )
        unused = released is not None
    unused = bool(unused and intent.status not in {"Deleting", "Deleted"})
    if unused:
        intent.status = "CancelledBeforeDispatch"
        intent.actual_replicas = 0
    elif stopped and intent.status not in {"Deleting", "Deleted"}:
        effects = await db.scalar(
            text(
                "SELECT EXISTS(SELECT 1 FROM controller_provider_requests WHERE "
                "operation_id=:operation OR (org_id=:org AND workspace_id=:workspace "
                "AND cluster_name=:capacity)) "
                "OR EXISTS(SELECT 1 FROM controller_capacity WHERE org_id=:org "
                "AND workspace_id=:workspace AND cluster_name=:capacity) "
                "OR EXISTS(SELECT 1 FROM controller_workload_submissions WHERE "
                "operation_id=:operation OR (org_id=:org AND workspace_id=:workspace "
                "AND allocation_id=:allocation))"
            ),
            {
                "operation": operation_id,
                "org": str(org_id),
                "workspace": str(workspace_id),
                "capacity": json.loads(original.request.parameters["execution_steps"])[
                    0
                ]["target"],
                "allocation": registration.allocation_id,
            },
        )
        if not effects:
            # Dispatch happened, so this is not CancelledBeforeDispatch. No
            # provider call started. Budget stays held unless the ledger verifies
            # the original closed cancellation; observed cost remains unknown.
            intent.status = "Failed"
            intent.actual_replicas = 0
            if recovered_unused is not None:
                from app.adapters.unused_cancellation_settlement import (
                    UnusedCancellation,
                )
                from harness_jobs.admission import Reservation

                unused_proof = (
                    Reservation(
                        recovered_unused["reservation_id"],
                        recovered_unused["job_id"],
                        recovered_unused["attempt_id"],
                    ),
                    UnusedCancellation(
                        principal,
                        operation_id,
                        str(deployment_id),
                        recovered_unused["fence_token"],
                    ),
                )
    await db.commit()
    if unused_proof is not None:
        # Release only after domain locks are committed. The ledger independently
        # revalidates the closed native fence and both stores, and replays its receipt.
        try:
            unused_receipt = await owner.ledger.release(
                reservation=unused_proof[0],
                reason="authenticated cancellation before any provider call",
                unused_cancellation=unused_proof[1],
            )
        except Exception as error:
            raise _translate(error) from error
    cleanup_error = None
    if not unused and unused_proof is None:
        from app.services.cancelled_execution_cleanup import observe_cancelled

        try:
            await observe_cancelled(
                request, owner, intent, original, operation_id, db=db
            )
        except Exception as error:
            # Cancellation is already committed. A denied/incomplete provider
            # observation must not undo it or claim that cleanup succeeded.
            cleanup_error = "Owner cleanup observation is unavailable or incomplete"
            logging.getLogger(__name__).warning(
                "Cancellation cleanup deferred operation_id=%s exception_type=%s reason=%s",
                operation_id,
                type(error).__name__,
                str(error)[:300]
                if isinstance(error, OperationRefused)
                else "observation unavailable",
            )
        await db.refresh(intent)
        async with owner.operation_connect() as connection:
            state = await connection.fetchrow(
                "SELECT state,cancel_requested_at IS NOT NULL AS requested FROM harness_operations "
                "WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3",
                operation_id,
                str(org_id),
                str(workspace_id),
            )
    if (intent.status == "Deleted" or unused_receipt is not None) and state[
        "state"
    ] in {
        "succeeded",
        "failed",
        "cancelled",
    }:
        from app.services.capacity_requests import refresh_owner_cancelled_child

        await refresh_owner_cancelled_child(
            request,
            db,
            principal,
            intent,
            original,
            registration,
            unused_receipt=unused_receipt,
        )
        await db.commit()
    return {
        **({"cleanup_detail": cleanup_error} if cleanup_error else {}),
        "deployment_id": str(intent.id),
        "workspace_id": str(workspace_id),
        "operation_id": operation_id,
        "operation_state": state["state"],
        "cancellation_requested": state["requested"],
        "status": intent.status,
        "cleanup_status": "not-required"
        if unused or unused_proof is not None
        else (
            "confirmed"
            if intent.status == "Deleted"
            and state["state"] in {"succeeded", "failed", "cancelled"}
            else "unconfirmed"
        ),
        "observed_cost_micros": None,
        "budget_released": bool(unused or unused_proof is not None),
    }
