"""Release an already recovered, closed cancellation that never called a provider.

This is not provider-inventory settlement or a new execution/recovery claim. The
original cancellation owner supplies no disposition: both stores are rechecked
under the closed operation/fence locks before the existing ledger releases its
original reservation. A domain receipt survives a lost shared acknowledgement.
"""

import hashlib
import json
from dataclasses import dataclass

from harness_jobs.admission import (
    BudgetDenied,
    ReservationState,
    _record_reservation_state,
)
from harness_jobs.identity import ResolvedPrincipal, decode_payload, payload_digest
from harness_jobs.execution import audit


@dataclass(frozen=True)
class UnusedCancellation:
    principal: ResolvedPrincipal
    operation_id: str
    deployment_id: str
    expected_fence: int


async def release(ledger, reservation, proof):
    if (
        not isinstance(proof, UnusedCancellation)
        or not isinstance(proof.principal, ResolvedPrincipal)
        or not proof.principal.may_provision
        or type(proof.expected_fence) is not int
    ):
        raise BudgetDenied("unused cancellation authority unavailable")
    principal = proof.principal
    connect = ledger._operation_connect or ledger._connect
    async with connect() as shared, shared.transaction():
        row = await shared.fetchrow(
            "SELECT o.*,l.closed_at,l.closed_holder,l.closed_attempt_id,l.holder,l.fence_token,"
            "c.requester,c.reservation_id,c.reservation_state,c.plan_digest AS consumed_digest,"
            "c.max_resource_units,c.max_runtime_seconds,c.max_cost_micros "
            "FROM harness_operations o JOIN harness_operation_leases l USING(operation_id) "
            "JOIN harness_approval_consumption c USING(operation_id) "
            "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3 "
            "AND l.org_id=o.org_id AND l.workspace_id=o.workspace_id "
            "AND c.org_id=o.org_id AND c.workspace_id=o.workspace_id FOR UPDATE OF o,l,c",
            proof.operation_id,
            principal.org_id,
            principal.workspace_id,
        )
        if (
            row is None
            or row["requester"] != principal.subject
            or row["state"] != "cancelled"
            or row["cleanup_required"]
            or row["cancel_requested_at"] is None
            or not row["cancel_requested_by"]
            or row["closed_at"] is None
            or row["holder"] is not None
            or row["fence_token"] != proof.expected_fence
            or proof.expected_fence < 1
            or row["reservation_state"] not in {"retained", "released"}
            or (row["reservation_id"], row["job_id"], row["attempt_id"])
            != (reservation.reservation_id, reservation.job_id, reservation.attempt_id)
        ):
            raise BudgetDenied("original closed unused cancellation changed")
        request = decode_payload(row["request_payload"])
        parameters = request.parameters
        if (
            request.action != "provision"
            or payload_digest(request) != row["plan_digest"]
            or row["consumed_digest"] != row["plan_digest"]
            or parameters.get("controller_deployment_id") != proof.deployment_id
        ):
            raise BudgetDenied("original cancellation request changed")
        try:
            allocation = parameters["allocation_id"]
            capacity = json.loads(parameters["execution_steps"])[0]["target"]
        except (KeyError, ValueError, TypeError, IndexError):
            raise BudgetDenied("original cancellation allocation unavailable") from None
        native_audit = await shared.fetchrow(
            "SELECT event,recorded_at FROM harness_execution_audit WHERE operation_id=$1 "
            "AND org_id=$2 AND workspace_id=$3 AND fence_token=$4 AND allowed "
            "AND event IN ('recovery.cancellation_ready','recovery.retry') "
            "ORDER BY recorded_at,event LIMIT 1",
            proof.operation_id,
            principal.org_id,
            principal.workspace_id,
            proof.expected_fence,
        )
        effects = await shared.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=$1) "
            "OR EXISTS(SELECT 1 FROM harness_allocation_resource "
            "WHERE org_id=$2 AND workspace_id=$3 AND allocation_id=$4)",
            proof.operation_id,
            principal.org_id,
            principal.workspace_id,
            allocation,
        )
        if native_audit is None or effects:
            raise BudgetDenied("unused cancellation has no authoritative no-call fence")
        async with ledger._session() as domain:
            registered = await domain.fetchval(
                "SELECT EXISTS(SELECT 1 FROM controller_deployment_operations WHERE "
                "operation_id=$1 AND org_id=$2 AND workspace_id=$3 AND deployment_id=$4 "
                "AND plan_digest=$5 AND allocation_id=$6 AND action='provision')",
                proof.operation_id,
                principal.org_id,
                principal.workspace_id,
                proof.deployment_id,
                row["plan_digest"],
                allocation,
            )
            effects = await domain.fetchval(
                "SELECT EXISTS(SELECT 1 FROM controller_provider_requests WHERE operation_id=$1 "
                "OR (org_id=$2 AND workspace_id=$3 AND cluster_name=$4)) "
                "OR EXISTS(SELECT 1 FROM controller_capacity WHERE org_id=$2 AND workspace_id=$3 AND cluster_name=$4) "
                "OR EXISTS(SELECT 1 FROM controller_workload_submissions WHERE operation_id=$1 "
                "OR (org_id=$2 AND workspace_id=$3 AND allocation_id=$5))",
                proof.operation_id,
                principal.org_id,
                principal.workspace_id,
                capacity,
                allocation,
            )
            held = await ledger._fetch_locked(
                domain, reservation.job_id, reservation.attempt_id
            )
            if (
                not registered
                or effects
                or held is None
                or held["org_id"] != principal.org_id
                or held["workspace_id"] != principal.workspace_id
                or held["reservation_id"] != reservation.reservation_id
                or held["state"] not in {"retained", "released"}
                or any(
                    held[key] != row[key]
                    for key in (
                        "max_resource_units",
                        "max_runtime_seconds",
                        "max_cost_micros",
                    )
                )
            ):
                raise BudgetDenied("unused cancellation domain evidence changed")
            payload = json.dumps(
                {
                    "kind": "recovered-cancellation-before-provider",
                    "operation_id": proof.operation_id,
                    "deployment_id": proof.deployment_id,
                    "org_id": principal.org_id,
                    "workspace_id": principal.workspace_id,
                    "requester": principal.subject,
                    "reservation_id": reservation.reservation_id,
                    "job_id": reservation.job_id,
                    "attempt_id": reservation.attempt_id,
                    "plan_digest": row["plan_digest"],
                    "allocation_id": allocation,
                    "closed_at": row["closed_at"].isoformat(),
                    "source_fence": proof.expected_fence,
                    "native_event": native_audit["event"],
                    "native_event_at": native_audit["recorded_at"].isoformat(),
                    "provider_calls": 0,
                    "domain_effects": 0,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            digest = hashlib.sha256(payload.encode()).hexdigest()
            receipt_id = "unused-cancellation:" + digest
            receipt = await domain.fetchrow(
                "SELECT receipt_id,payload_digest,payload_json,reservation_id,disposition FROM operation_settlement_receipts "
                "WHERE operation_id=$1 AND claim_fence_token=$2",
                proof.operation_id,
                proof.expected_fence,
            )
            if receipt is not None and (
                receipt["receipt_id"] != receipt_id
                or receipt["payload_digest"] != digest
                or receipt["payload_json"] != payload
                or receipt["reservation_id"] != reservation.reservation_id
                or receipt["disposition"] != "released"
            ):
                raise BudgetDenied("unused cancellation receipt changed")
            if held["state"] == "released" and receipt is None:
                raise BudgetDenied("unused cancellation release receipt unavailable")
            await ledger._settle_on(
                domain, reservation, "released", receipt_id, unused_proven=True
            )
            if receipt is None:
                await domain.execute(
                    "INSERT INTO operation_settlement_receipts(receipt_id,operation_id,reservation_id,"
                    "payload_digest,payload_json,disposition,claim_fence_token,accepted_at) "
                    "VALUES($1,$2,$3,$4,$5,'released',$6,now())",
                    receipt_id,
                    proof.operation_id,
                    reservation.reservation_id,
                    digest,
                    payload,
                    proof.expected_fence,
                )
        # Domain release/receipt committed first. Failure here leaves a harmless
        # retained shared hold; repeating cancellation acknowledges the same receipt.
        await _record_reservation_state(
            shared, operation_id=proof.operation_id, state=ReservationState.RELEASED
        )
        if row["reservation_state"] != "released":
            await audit(
                shared,
                operation_id=proof.operation_id,
                org_id=principal.org_id,
                workspace_id=principal.workspace_id,
                event="cancel.unused_budget_released",
                actor=principal.subject,
                allowed=True,
                fence_token=proof.expected_fence,
                detail=receipt_id,
            )
    return receipt_id
