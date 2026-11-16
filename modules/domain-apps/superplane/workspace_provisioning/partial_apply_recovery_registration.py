"""Read historical preparation linkage without restoring its source's authority."""

import json
from dataclasses import replace

from harness_jobs.allocation import allocation_id_for
from harness_jobs.identity import OperationState, decode_payload, payload_digest
from harness_jobs.store import _record

from .artifacts import digest
from .partial_apply_plan import require
from .partial_apply_request import preparation_request


async def registration_values(
    connection, domain, *, operation_id, org_id, workspace_id
):
    row = await connection.fetchrow(
        "SELECT * FROM harness_operations WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3",
        operation_id,
        org_id,
        workspace_id,
    )
    require(row is not None, "preparation admission unavailable")
    request = decode_payload(row["request_payload"])
    require(
        request.action == "provision"
        and request.parameters.get("lifecycle_phase") == "prepare-partial-apply",
        "historical registration is only for original preparation recovery",
    )
    source_id = request.parameters["partial_apply_source_operation_id"]
    source_row = await connection.fetchrow(
        "SELECT * FROM harness_operations WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3",
        source_id,
        org_id,
        workspace_id,
    )
    require(source_row is not None, "original apply unavailable")
    if source_row["state"] == "running":
        from .partial_apply_request import registration_values as current_registration

        return await current_registration(
            connection,
            domain,
            operation_id=operation_id,
            org_id=org_id,
            workspace_id=workspace_id,
        )
    registration = await domain.fetchrow(
        "SELECT * FROM workspace_partial_apply_preparations WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3",
        operation_id,
        org_id,
        workspace_id,
    )
    require(registration is not None, "preparation is not registered")
    source = _record(source_row)
    evidence = json.loads(registration["owner_evidence_json"])
    closure = await connection.fetchrow(
        "SELECT l.fence_token,l.closed_at,l.holder,l.closed_holder,l.closed_attempt_id,"
        "r.receipt_id,r.payload_digest,r.accounting,r.delivered_at "
        "FROM harness_operation_leases l JOIN harness_recovery_settlements r "
        "ON r.operation_id=l.operation_id AND r.claim_fence_token=l.fence_token "
        "AND r.claim_holder=l.closed_holder AND r.claim_attempt_id=l.closed_attempt_id "
        "WHERE l.operation_id=$1 AND l.org_id=$2 AND l.workspace_id=$3 "
        "AND r.org_id=$2 AND r.workspace_id=$3 AND r.job_id=$4 AND r.attempt_id=$5",
        source_id,
        org_id,
        workspace_id,
        source.job_id,
        source.attempt_id,
    )
    require(
        source.state == OperationState.UNKNOWN
        and source.version == registration["source_version"] + 1
        and not source_row["cleanup_required"]
        and source_row["cancel_requested_at"] is None
        and closure is not None
        and closure["closed_at"] is not None
        and closure["holder"] is None
        and closure["fence_token"] > registration["source_fence"]
        and closure["delivered_at"] is not None,
        "original apply lacks its exact acknowledged retained closure",
    )
    accounting = closure["accounting"]
    if isinstance(accounting, str):
        accounting = json.loads(accounting)
    require(
        digest(accounting) == closure["payload_digest"]
        and closure["receipt_id"] == "recovery:" + closure["payload_digest"]
        and accounting.get("action") == "unknown"
        and accounting.get("budget") == "retain"
        and all(
            accounting.get(key) == value
            for key, value in {
                "operation_id": source_id,
                "org_id": org_id,
                "workspace_id": workspace_id,
                "job_id": source.job_id,
                "attempt_id": source.attempt_id,
            }.items()
        )
        and accounting.get("claim")
        == {
            "holder": closure["closed_holder"],
            "attempt_id": closure["closed_attempt_id"],
            "fence_token": closure["fence_token"],
        },
        "original apply retained receipt changed",
    )
    paid = await connection.fetchrow(
        "SELECT * FROM harness_approval_consumption WHERE operation_id=$1", source_id
    )
    require(
        paid is not None
        and paid["reservation_state"] in {"confirmed", "retained"}
        and all(
            paid[key] == int(decode_payload(source.request_payload).parameters[key])
            for key in ("max_resource_units", "max_runtime_seconds", "max_cost_micros")
        )
        and all(
            paid[key] == getattr(source, key)
            for key in ("org_id", "workspace_id", "plan_digest")
        ),
        "original apply retained admission changed",
    )
    budget = await domain.fetchrow(
        "SELECT * FROM operation_budget_reservations WHERE reservation_id=$1",
        paid["reservation_id"],
    )
    require(
        budget is not None
        and budget["state"] == "retained"
        and budget["job_id"] == source.job_id
        and budget["attempt_id"] == source.attempt_id
        and all(
            budget[key] == paid[key]
            for key in (
                "org_id",
                "workspace_id",
                "max_resource_units",
                "max_runtime_seconds",
                "max_cost_micros",
            )
        ),
        "original apply retained budget changed",
    )
    accepted = await domain.fetchrow(
        "SELECT * FROM operation_settlement_receipts WHERE operation_id=$1 AND receipt_id=$2",
        source_id,
        closure["receipt_id"],
    )
    require(
        accepted is not None
        and accepted["accepted_at"] is not None
        and accepted["reservation_id"] == paid["reservation_id"]
        and accepted["claim_fence_token"] == closure["fence_token"]
        and accepted["payload_digest"] == closure["payload_digest"]
        and accepted["disposition"] == "retained"
        and json.loads(accepted["payload_json"]) == accounting,
        "original apply lacks its accepted retained budget receipt",
    )
    # Reconstruct only the sealed historical recipe. This immutable value has no
    # grant and is never written, resolved as a current operation or executed.
    historical = replace(
        source, state=OperationState.RUNNING, version=registration["source_version"]
    )
    expected = preparation_request(historical, evidence)
    preparation_paid = await connection.fetchrow(
        "SELECT * FROM harness_approval_consumption WHERE operation_id=$1", operation_id
    )
    require(
        request == expected
        and payload_digest(request) == row["plan_digest"]
        and preparation_paid is not None
        and preparation_paid["reservation_state"]
        in {"confirmed", "retained", "released"}
        and preparation_paid["max_resource_units"]
        == preparation_paid["max_cost_micros"]
        == 0
        and preparation_paid["max_runtime_seconds"]
        == int(request.parameters["max_runtime_seconds"])
        and preparation_paid["requester"] == paid["requester"]
        and all(
            preparation_paid[key] == row[key]
            for key in ("org_id", "workspace_id", "plan_digest")
        ),
        "historical preparation changed original scope or approval",
    )
    values = {
        "operation_id": operation_id,
        "org_id": org_id,
        "workspace_id": workspace_id,
        "source_operation_id": source_id,
        "source_fence": evidence["source_fence"],
        "source_version": historical.version,
        "plan_digest": row["plan_digest"],
        "owner_evidence_sha256": digest(evidence),
        "original_allocation_id": allocation_id_for(source),
    }
    require(
        all(registration[key] == value for key, value in values.items()),
        "historical preparation registration changed",
    )
    require(
        await domain.fetchval(
            "SELECT EXISTS(SELECT 1 FROM workspaces WHERE id::text=$1 AND org_id::text=$2 "
            "AND provisioning_operation_id=$3 AND status='Provisioning' AND cluster_id IS NULL AND is_default=false)",
            workspace_id,
            org_id,
            source_id,
        ),
        "workspace no longer belongs to the original retained apply",
    )
    return {
        **dict(registration),
        "recovery_source_receipt": closure["receipt_id"],
    }, evidence
