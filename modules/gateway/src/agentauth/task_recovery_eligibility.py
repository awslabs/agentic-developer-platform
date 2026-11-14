"""Read-only eligibility for a new Task after a conclusively stopped failure.

This reader never resumes, cancels, settles, or grants anything. The ordinary
new-Task admission path remains responsible for current enrollment and budget.
"""

from __future__ import annotations

import os
from dataclasses import replace
from decimal import Decimal, InvalidOperation

from botocore.exceptions import BotoCoreError, ClientError
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_budget import TaskBudgetError, _restore_target, task_budget
from src.tasks.artifact_retention import validate_retention_marker
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _deserialize, _serialize


def blocked(code, message):
    return {"allowed": False, "blocker": {"code": code, "message": message}}


def _inventory(repository, *, table, partition, prefix=None):
    condition = "event_id = :task"
    values = {":task": partition}
    if prefix:
        condition += " AND begins_with(arrived_at, :prefix)"
        values[":prefix"] = prefix
    response = repository._client.query(
        TableName=table, KeyConditionExpression=condition, ExpressionAttributeValues=_serialize(values), ConsistentRead=True, Limit=512
    )
    if response.get("LastEvaluatedKey") or len(response.get("Items", [])) >= 512:
        raise TaskStoreError("Task recovery inventory exceeds its bound")
    return [_deserialize(row) for row in response.get("Items", [])]


def _read(repository, task_id, tenant, principal, validation_table):
    task = repository.read_task(task_id)
    scope = {"tenant": tenant, "canonical_principal": principal}
    if not task or task.get("scope") != scope:
        return blocked("task_recovery_unconfirmed", "The owned Task recovery record is unavailable.")
    if task.get("state") != "failed":
        return blocked("task_not_failed", "Only a failed repair can create a linked successor.")
    if "artifact_retention" in task:
        try:
            retained = validate_retention_marker(task)["status"] == "complete"
        except TaskStoreError:
            retained = False
        if not retained:
            return blocked("task_artifact_retention_unconfirmed", "Native terminal artifact retention has not completed.")
    stop = task.get("stop_evidence") or {}
    stopped = (task.get("child_exit") or {}).get("confirmed") is True or (
        task.get("server_workload_terminated") is True and stop.get("workload_terminated") is True
    )
    if (
        not stopped
        or task.get("queue_ack_status") != "confirmed"
        or task.get("recovery_required") is not False
        or not task.get("runtime_attempt_id")
        or not task.get("terminal_event_id")
        or not task.get("finalize_digest")
    ):
        return blocked("task_stop_unconfirmed", "Task termination, queue acknowledgement or native recovery is not confirmed.")
    identity = {
        "task_id": task_id,
        "invocation_id": task["invocation_id"],
        "generation": task["generation"],
        "runtime_attempt_id": task["runtime_attempt_id"],
        "tenant": tenant,
        "canonical_principal": principal,
    }
    grant = repository._get_authority("TENANT#" + tenant, f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}") or {}
    if (
        any(grant.get(key) != identity[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id"))
        or grant.get("execution_capacity_released") is not True
    ):
        return blocked("task_capacity_release_unconfirmed", "The exact Task attempt has not confirmed execution-capacity release.")
    operations = _inventory(repository, table=repository.table_name, partition=task_ops_partition(task_id))
    model_rows = []
    unresolved_reads = []
    for row in operations:
        key = row["arrived_at"]
        if key.startswith("PUBLICATION#"):
            return blocked("task_publication_reconciliation_required", "A publication was prepared or attempted; reconcile it before another repair.")
        if not key.startswith(("MODEL#", "TOOL#")):
            continue
        if row.get("scope") != scope or any(
            row.get(field) != identity[field] for field in ("task_id", "invocation_id", "generation", "runtime_attempt_id")
        ):
            return blocked("task_operation_scope_unconfirmed", "Task operation inventory does not match the stopped attempt.")
        rejected_no_send = key.startswith("MODEL#") and row.get("operation_status") == "rejected" and row.get("handoff") == "not_started"
        if row.get("operation_status") != "confirmed" and not rejected_no_send:
            if key.startswith("TOOL#") and row.get("tool") == "task_board.read":
                unresolved_reads.append(row)
            else:
                return blocked("task_operation_outcome_unconfirmed", "A model or tool operation still has an unconfirmed outcome.")
        if key.startswith("MODEL#"):
            model_rows.append(row)
    if not validation_table:
        return blocked("task_validation_inventory_unavailable", "The deployment has not configured the native validation inventory reader.")
    native = repository._client.get_item(
        TableName=validation_table, Key=_serialize({"event_id": task_partition(task_id), "arrived_at": "META"}), ConsistentRead=True
    ).get("Item")
    native = _deserialize(native) if native else {}
    if (
        native.get("scope") != scope
        or native.get("runtime_attempt_id") != identity["runtime_attempt_id"]
        or native.get("generation") != identity["generation"]
        or native.get("validation_closed_attempt") != identity["runtime_attempt_id"]
        or native.get("validation_active_operation")
    ):
        return blocked("task_validation_stop_unconfirmed", "The validation service has not confirmed closure of this exact attempt.")
    jobs = _inventory(repository, table=validation_table, partition=task_partition(task_id), prefix="VALIDATION#")
    if len(jobs) != int(native.get("validation_operation_count", 0)) or len(jobs) > 128:
        return blocked("task_validation_inventory_unconfirmed", "The validation service job inventory is incomplete.")
    for job in jobs:
        if job.get("identity") != identity or job.get("phase") not in {"completed", "cancelled"}:
            return blocked("task_validation_stop_unconfirmed", "A validation job is still running, unknown, or belongs to another attempt.")
        if job.get("request_digest") != payload_digest({"identity": identity, "request": job.get("request")}):
            return blocked("task_validation_inventory_unconfirmed", "The validation job binding does not match its receipt.")
    if unresolved_reads:
        from src.agentauth.task_board_read_recovery import has_read_closure

        if len(unresolved_reads) != 1 or not has_read_closure(
            task=task, grant=grant, operations=operations, validation=[native, *jobs], tool=unresolved_reads[0]
        ):
            return blocked("task_operation_outcome_unconfirmed", "A model or tool operation still has an unconfirmed outcome.")
    return {"task": task, "grant": grant, "operations": operations, "models": model_rows, "validation": native, "jobs": jobs, "identity": identity}


async def inspect_recovery(repository, *, task_id, tenant, principal, validation_table=None, budget=None):
    """Return a safe blocker or a sealed proof from actual native readback."""
    validation_table = os.environ.get("ADP_VALIDATION_TABLE", "") if validation_table is None else validation_table
    try:
        evidence = await run_in_threadpool(_read, repository, task_id, tenant, principal, validation_table)
        if "allowed" in evidence:
            return evidence
        task, grant = evidence["task"], evidence["grant"]
        reservation = task.get("budget_reservation")
        if not reservation:
            return blocked("task_budget_settlement_unconfirmed", "The original Task admission reservation is unavailable.")
        budget = budget or task_budget(repository)
        amount = Decimal(0)
        for row in evidence["models"]:
            if row.get("operation_status") == "rejected" and row.get("handoff") == "not_started":
                cost = Decimal(0)  # Native no-send proof, never a missing-cost default.
            else:
                pricing = row.get("pricing_decision") or {}
                if pricing.get("confidence") != "verified" or row.get("usage_logged") is not True or not row.get("provider_request_id"):
                    return blocked("task_model_cost_unconfirmed", "A model operation lacks confirmed usage and verified pricing.")
                cost = Decimal(str(pricing["ledger_cost_usd"]))
            if not cost.is_finite() or cost < 0:
                raise TaskBudgetError("Invalid native operation cost")
            amount += cost
            if row.get("reservation_status") != "not_reserved":
                target = replace(budget._target(scope="task:" + task_id, cap=grant["limits"]["max_usd"]), entity_type="run")
                await budget.verify_settlement(row["turn_id"], cost, [target])
        await budget.verify_settlement(reservation["reservation_id"], amount, [_restore_target(value) for value in reservation["targets"]])
        # Terminal state alone does not stop late settlement. Re-read the exact
        # inventories after ledger reads; changed evidence must be reviewed again.
        refreshed = await run_in_threadpool(_read, repository, task_id, tenant, principal, validation_table)
        if "allowed" in refreshed or refreshed != evidence:
            return blocked("task_recovery_changed", "Native recovery evidence changed during verification; read it again.")
        proof = {
            "identity": evidence["identity"],
            "task_version": task["version"],
            "terminal_event_id": task["terminal_event_id"],
            "finalize_digest": task["finalize_digest"],
            "operation_inventory_sha256": payload_digest(evidence["operations"]),
            "validation_inventory_sha256": payload_digest({"meta": evidence["validation"], "jobs": evidence["jobs"]}),
            "reservation_id": reservation["reservation_id"],
            "priced_total_usd": str(amount),
        }
        return {"allowed": True, "blocker": None, "proof": proof}
    except (BotoCoreError, ClientError, TaskStoreError):
        return blocked("task_recovery_unconfirmed", "The native Task or validation inventory could not be read.")
    except (TaskBudgetError, InvalidOperation, KeyError, ValueError, TypeError, RuntimeError, RedisError):
        return blocked("task_budget_settlement_unconfirmed", "Native usage or budget settlement is not confirmed.")
