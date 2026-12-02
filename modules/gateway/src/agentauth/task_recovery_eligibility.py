"""Read-only eligibility for a new Task after a conclusively stopped failure.

This reader never resumes, cancels, settles, or grants anything. The ordinary
new-Task admission path remains responsible for current enrollment and budget.
"""

from __future__ import annotations

import os
import re
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_budget import TaskBudgetError, _restore_target, task_budget
from src.tasks.artifact_retention import validate_retention_marker
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _deserialize, _serialize


def blocked(code, message):
    return {"allowed": False, "blocker": {"code": code, "message": message}}


def stopped_source_preparations(task, grant, operations, *, now=None):
    """Classify exact source coordination rows without inventing a closure.

    Confirmed preparation requires the atomically committed source receipt.
    Pending preparation stays pending; only after every native time fence has
    elapsed may a conclusively stopped Task proceed to the other recovery checks.
    This does not assert that a provider fetch or temporary S3 write never ran.
    """
    rows = [
        row for row in operations if row.get("arrived_at", "").startswith("SOURCE_PREPARATION") or row.get("record_type") == "TASK_SOURCE_PREPARATION"
    ]
    if not rows:
        return []
    if len(rows) != 1:
        raise ValueError("Source preparation inventory is not singular")
    scope = task["scope"]
    identity = {key: task[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")} | scope
    frozen = grant.get("repository_binding")
    if not isinstance(frozen, dict) or set(frozen) != {"alias", "binding"} or not isinstance(frozen["binding"], dict):
        raise ValueError("Source preparation repository authority is unavailable")
    binding = {"identity": identity, "repository_binding": frozen}
    digest = payload_digest(binding)
    partition = task_ops_partition(task["task_id"])
    row = rows[0]
    required = {
        "event_id",
        "arrived_at",
        "record_type",
        "schema_version",
        "binding",
        "request_digest",
        "owner_token",
        "operation_status",
        "deadline_at",
        "lease_expires_at",
        "worker_authorized_until",
    }
    if (
        set(row) - {"selected_commit"} != required
        or row["event_id"] != partition
        or row["arrived_at"] != "SOURCE_PREPARATION#" + digest
        or row["record_type"] != "TASK_SOURCE_PREPARATION"
        or row["schema_version"] != "1.0"
        or row["binding"] != binding
        or row["request_digest"] != digest
    ):
        raise ValueError("Source preparation identity or schema differs")
    if not isinstance(row["owner_token"], str):
        raise ValueError("Source preparation owner is invalid")
    owner = UUID(row["owner_token"])
    if owner.version != 4 or str(owner) != row["owner_token"]:
        raise ValueError("Source preparation owner is invalid")
    times = {}
    for field in ("deadline_at", "lease_expires_at", "worker_authorized_until"):
        value = row[field]
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", value):
            raise ValueError("Source preparation time fence is invalid")
        times[field] = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    if any(times[field] > times["deadline_at"] for field in ("lease_expires_at", "worker_authorized_until")):
        raise ValueError("Source preparation time fence exceeds its deadline")
    selected = row.get("selected_commit")
    pinned = frozen["binding"].get("source_revision")
    if selected is not None and (
        not isinstance(selected, str) or not re.fullmatch(r"[a-f0-9]{40}", selected) or pinned is not None and selected != pinned
    ):
        raise ValueError("Source preparation selected commit differs")
    sources = [item for item in operations if item.get("arrived_at", "").startswith("SOURCE#")]
    if row["operation_status"] == "confirmed":
        if (
            len(sources) != 1
            or selected is None
            or sources[0].get("event_id") != partition
            or sources[0].get("arrived_at") != "SOURCE#" + digest
            or sources[0].get("record_type") != "TASK_SOURCE"
            or sources[0].get("schema_version") != "1.0"
            or sources[0].get("binding") != binding
            or sources[0].get("commit") != selected
        ):
            raise ValueError("Confirmed source preparation lacks its exact source receipt")
    elif row["operation_status"] == "pending":
        if sources or max(times.values()) > (now or datetime.now(UTC)):
            raise ValueError("Source preparation is active or its outcome is inconsistent")
    else:
        raise ValueError("Source preparation outcome is unconfirmed")
    return rows


def _inventory(repository, *, table, partition, prefix=None):
    condition = "event_id = :task"
    values = {":task": partition}
    if prefix:
        condition += " AND begins_with(arrived_at, :prefix)"
        values[":prefix"] = prefix
    arguments = dict(TableName=table, KeyConditionExpression=condition, ExpressionAttributeValues=_serialize(values), ConsistentRead=True, Limit=512)
    rows = []
    previous_key = None
    # DynamoDB can stop at 1 MiB before reaching Limit. Preserve the existing
    # total-row bound while collecting every page for the later stable re-read.
    for _ in range(512):
        response = repository._client.query(**arguments)
        page = [_deserialize(row) for row in response.get("Items", [])]
        if len(rows) + len(page) >= 512:
            raise TaskStoreError("Task recovery inventory exceeds its bound")
        for row in page:
            key = row.get("arrived_at")
            if (
                row.get("event_id") != partition
                or not isinstance(key, str)
                or (prefix and not key.startswith(prefix))
                or (previous_key is not None and key <= previous_key)
            ):
                raise TaskStoreError("Task recovery inventory is out of scope or does not advance")
            previous_key = key
        rows.extend(page)
        cursor = response.get("LastEvaluatedKey")
        if not cursor:
            return rows
        # This exact partition query has no filter: a continuation must name
        # the last returned item. Empty, repeated, or skipped pages are unsafe.
        if not page or cursor != _serialize({"event_id": partition, "arrived_at": previous_key}):
            raise TaskStoreError("Task recovery inventory continuation does not advance")
        arguments["ExclusiveStartKey"] = cursor
        arguments["Limit"] = 512 - len(rows)
    raise TaskStoreError("Task recovery inventory exceeds its page bound")


def _read(repository, task_id, tenant, principal, validation_table, *, setup_reconciliation=False):
    task = repository.read_task(task_id)
    scope = {"tenant": tenant, "canonical_principal": principal}
    if not task or task.get("scope") != scope:
        return blocked("task_recovery_unconfirmed", "The owned Task recovery record is unavailable.")
    if task.get("state") != "failed" and not (
        setup_reconciliation and task.get("state") == "completed" and task.get("persona") == "agent-task-gpt-l5-service-setup"
    ):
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
    # Completion observation can only follow publication. Even a failed or
    # expired observer cannot authorize a second repair of that publication.
    if any(
        row.get("arrived_at", "").startswith(("COMPLETION_PREPARATION", "COMPLETION#")) or row.get("record_type") == "TASK_COMPLETION_PREPARATION"
        for row in operations
    ):
        return blocked(
            "task_publication_reconciliation_required", "Completion or its preparation exists; reconcile the publication before another repair."
        )
    try:
        stopped_source_preparations(task, grant, operations)
    except (KeyError, ValueError, TypeError, AttributeError):
        return blocked(
            "task_source_preparation_unconfirmed", "The exact repository-source preparation is active, malformed, or lacks its native source receipt."
        )
    model_rows = []
    unresolved_reads = []
    unresolved_artifact_reads = []
    unresolved_updates = []
    unresolved_validations = []
    unresolved_setup = []
    publications = []
    unresolved_publications = []
    for row in operations:
        key = row["arrived_at"]
        if key.startswith("PUBLICATION#"):
            publications.append(row)
            continue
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
            elif key.startswith("TOOL#") and row.get("tool") == "task_artifacts.read":
                unresolved_artifact_reads.append(row)
            elif key.startswith("TOOL#") and row.get("tool") == "task_board.update":
                unresolved_updates.append(row)
            elif key.startswith("TOOL#") and row.get("tool") == "change.create":
                unresolved_publications.append(row)
            elif key.startswith("TOOL#") and row.get("tool") == "validation.run":
                unresolved_validations.append(row)
            elif setup_reconciliation and key.startswith("TOOL#") and row.get("tool") == "l5_setup.execute":
                unresolved_setup.append(row)
            else:
                return blocked("task_operation_outcome_unconfirmed", "A model or tool operation still has an unconfirmed outcome.")
        if key.startswith("MODEL#"):
            if row.get("operation_status") == "confirmed" and row.get("stop_reason") == "refusal":
                return blocked("task_model_provider_refused", "The model provider refused this request. This Task cannot be retried.")
            model_rows.append(row)
    if not validation_table:
        return blocked("task_validation_inventory_unavailable", "The deployment has not configured the native validation inventory reader.")
    native = repository._client.get_item(
        TableName=validation_table, Key=_serialize({"event_id": task_partition(task_id), "arrived_at": "META"}), ConsistentRead=True
    ).get("Item")
    native = _deserialize(native) if native else {}
    no_validation_executor = False
    if not native and setup_reconciliation:
        from src.agentauth.task_setup_policy import codex_setup_without_validation

        # Intrinsic setup tools never admit the detached validation executor.
        # Absence is meaningful only with its exact frozen authority AND an
        # empty complete partition. A missing marker for other Tasks still fails.
        no_validation_executor = codex_setup_without_validation(task, grant) and not _inventory(
            repository, table=validation_table, partition=task_partition(task_id)
        )
    if not no_validation_executor and (
        native.get("scope") != scope
        or native.get("runtime_attempt_id") != identity["runtime_attempt_id"]
        or native.get("generation") != identity["generation"]
        or native.get("validation_closed_attempt") != identity["runtime_attempt_id"]
        or native.get("validation_active_operation")
    ):
        return blocked("task_validation_stop_unconfirmed", "The validation service has not confirmed closure of this exact attempt.")
    jobs = [] if no_validation_executor else _inventory(repository, table=validation_table, partition=task_partition(task_id), prefix="VALIDATION#")
    if len(jobs) != int(native.get("validation_operation_count", 0)) or len(jobs) > 128:
        return blocked("task_validation_inventory_unconfirmed", "The validation service job inventory is incomplete.")
    for job in jobs:
        if job.get("identity") != identity or job.get("phase") not in {"completed", "cancelled"}:
            return blocked("task_validation_stop_unconfirmed", "A validation job is still running, unknown, or belongs to another attempt.")
        if job.get("request_digest") != payload_digest({"identity": identity, "request": job.get("request")}):
            return blocked("task_validation_inventory_unconfirmed", "The validation job binding does not match its receipt.")
    closure = None
    if publications or unresolved_publications:
        from src.agentauth.task_publication_recovery import publication_closure

        complete_validation = _inventory(repository, table=validation_table, partition=task_partition(task_id))
        if len(publications) != 1 or len(unresolved_publications) != 1 or complete_validation != [native, *jobs]:
            return blocked("task_publication_reconciliation_required", "Publication and complete validation evidence require reconciliation.")
        closure = publication_closure(
            repository=repository,
            task=task,
            grant=grant,
            operations=operations,
            validation=complete_validation,
            tool=unresolved_publications[0],
        )
        if closure is None:
            return blocked("task_publication_reconciliation_required", "The stopped publication lacks its exact independent audit.")
    if unresolved_validations:
        from src.agentauth.task_board_update_recovery import has_update_closure
        from src.agentauth.task_validation_recovery import cancelled_validation_tool

        corrected_input = (
            not jobs
            and len(unresolved_validations) == 1
            and has_update_closure(
                repository=repository,
                task=task,
                grant=grant,
                operations=operations,
                validation=[native],
                tool=unresolved_validations[0],
            )
        )
        if not corrected_input:
            try:
                cancelled_validation_tool(task=task, grant=grant, operations=operations, tools=unresolved_validations, jobs=jobs)
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                return blocked(
                    "task_operation_outcome_unconfirmed", "The pending validation tool lacks native cancellation or audited input-refusal evidence."
                )
    if unresolved_reads:
        from src.agentauth.task_board_read_recovery import has_read_closure

        if len(unresolved_reads) != 1 or not has_read_closure(
            task=task, grant=grant, operations=operations, validation=[native, *jobs], tool=unresolved_reads[0]
        ):
            return blocked("task_operation_outcome_unconfirmed", "A model or tool operation still has an unconfirmed outcome.")
    if unresolved_updates:
        from src.agentauth.task_board_update_recovery import has_update_closure

        if len(unresolved_updates) != 1 or not has_update_closure(
            repository=repository, task=task, grant=grant, operations=operations, validation=[native, *jobs], tool=unresolved_updates[0]
        ):
            return blocked("task_operation_outcome_unconfirmed", "A board update lacks its audited native no-effect reconciliation.")
    if unresolved_artifact_reads:
        from src.agentauth.task_board_update_recovery import has_update_closure

        if len(unresolved_artifact_reads) != 1 or not has_update_closure(
            repository=repository, task=task, grant=grant, operations=operations, validation=[native, *jobs], tool=unresolved_artifact_reads[0]
        ):
            return blocked("task_operation_outcome_unconfirmed", "An artifact read lacks its audited immutable-digest rejection proof.")
    return {
        "task": task,
        "grant": grant,
        "operations": operations,
        "models": model_rows,
        "validation": native,
        "jobs": jobs,
        "identity": identity,
        "publication_closure": closure,
        "unresolved_setup": unresolved_setup,
        "no_validation_executor": no_validation_executor,
    }


async def inspect_recovery(
    repository, *, task_id, tenant, principal, validation_table=None, budget=None, publication_visibility=None, setup_reconciler=None
):
    """Return a safe blocker or a sealed proof from actual native readback."""
    validation_table = os.environ.get("ADP_VALIDATION_TABLE", "") if validation_table is None else validation_table
    try:

        async def read():
            return await run_in_threadpool(
                _read, repository, task_id, tenant, principal, validation_table, setup_reconciliation=setup_reconciler is not None
            )

        evidence = await read()
        if "allowed" in evidence:
            return evidence
        setup_proof = None
        if setup_reconciler is not None:
            # Only the Product setup continuation host supplies this verifier.
            # It must prove the exact native configuration outcome; the original
            # unknown tool receipt remains immutable and unavailable as output.
            # Completed setup also needs native proof before report-only work.
            setup_proof = await setup_reconciler(evidence)
            if not isinstance(setup_proof, dict) or not setup_proof:
                return blocked("task_setup_reconciliation_required", "The stopped setup lacks verified native configuration evidence.")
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
        visibility = None
        closure = evidence["publication_closure"]
        if closure is not None:
            if publication_visibility is None:
                return blocked("task_publication_visibility_unconfirmed", "A fresh canonical provider and current owner check is required.")
            try:
                from src.agentauth.task_publication_visibility import validate_visibility

                visibility = await publication_visibility(closure["plan"]["basis"])
                validate_visibility(visibility, task_id=task_id, frozen=grant["repository_binding"])
            except Exception:
                return blocked("task_publication_visibility_unconfirmed", "Publication visibility or current owner authority could not be confirmed.")
        # Terminal state alone does not stop late settlement. Re-read the exact
        # inventories after ledger reads; changed evidence must be reviewed again.
        refreshed = await read()
        if "allowed" in refreshed or refreshed != evidence:
            return blocked("task_recovery_changed", "Native recovery evidence changed during verification; read it again.")
        if setup_proof is not None and await setup_reconciler(refreshed) != setup_proof:
            return blocked("task_recovery_changed", "Native setup evidence changed during verification; read it again.")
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
        if closure is not None:
            proof["publication_recovery_snapshot"] = closure["snapshot"]
            proof["publication_visibility_sha256"] = payload_digest(visibility)
        if setup_proof is not None:
            proof["setup_reconciliation"] = setup_proof
        if evidence["no_validation_executor"]:
            proof["validation_mode"] = "not_admitted_by_frozen_setup_contract"
        return {"allowed": True, "blocker": None, "proof": proof}
    except (BotoCoreError, ClientError, TaskStoreError):
        return blocked("task_recovery_unconfirmed", "The native Task or validation inventory could not be read.")
    except (TaskBudgetError, InvalidOperation, KeyError, ValueError, TypeError, RuntimeError, RedisError):
        return blocked("task_budget_settlement_unconfirmed", "Native usage or budget settlement is not confirmed.")
