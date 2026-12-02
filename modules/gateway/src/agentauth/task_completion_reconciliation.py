"""Read-only proof for a published Task stopped by the completion-ledger defect.

Never reopens a terminal Task or grants its expired worker authority. A Product
may separately accept this exact proof after current owner/provider checks.
Only a previously verified publication followed by confirmed report/read work
qualifies; changed code, uncertain operations and other failures remain stopped.
"""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from starlette.concurrency import run_in_threadpool

from src.agentauth.task_budget import _restore_target, task_budget
from src.agentauth.task_completion_service import KEY, OBSERVATION_VALID_SECONDS, PREPARATION_PREFIX, completion_policy
from src.agentauth.task_recovery_eligibility import _inventory, stopped_source_preparations
from src.tasks.artifact_retention import validate_retention_marker
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _protected_grant_digest
from src.tasks.task_commands import TaskCommands

SCHEMA = "task-report-completion-reconciliation/v1"
READ_TOOLS = frozenset({"task_board.read", "task_artifacts.list", "task_artifacts.read", "repository.state", "repository.list", "repository.read"})
IDENTITY = ("task_id", "invocation_id", "generation", "runtime_attempt_id")


def require(value, message):
    if not value:
        raise TaskStoreError(message)


def instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None, "Completion reconciliation time is unbound")
    return parsed


def basis(task, grant, operations, validation):
    identity = {key: task[key] for key in IDENTITY} | task["scope"]
    error = task.get("error") or {}
    require(
        task.get("state") == "failed"
        and task.get("persona") == "agent-task-gpt-developer"
        and task.get("recovery_required") is False
        and task.get("queue_ack_status") == "confirmed"
        and task.get("child_exit", {}).get("confirmed") is True
        and task.get("terminal_event_id")
        and task.get("finalize_digest")
        and error.get("code") == "process_failed"
        and error.get("message") == "Codex Task did not complete with validated output and current authority."
        and not task.get("committed_result_refs")
        and grant.get("execution_capacity_released") is True
        and all(grant.get(key) == value for key, value in identity.items())
        and _protected_grant_digest(grant) == task.get("grant_digest"),
        "Exact stopped completion failure and released authority are required",
    )
    require(validate_retention_marker(task)["status"] == "complete", "Task artifact retention is incomplete")
    stopped_source_preparations(task, grant, operations)
    require(
        all(
            row["arrived_at"].startswith(("MODEL#", "TOOL#", "SOURCE#", "SOURCE_PREPARATION#", "PUBLICATION#", KEY, PREPARATION_PREFIX))
            for row in operations
        ),
        "Unexpected operation inventory cannot be reconciled",
    )
    completions = [row for row in operations if row["arrived_at"] == KEY]
    preparations = [row for row in operations if row["arrived_at"].startswith(PREPARATION_PREFIX)]
    publications = [row for row in operations if row["arrived_at"].startswith("PUBLICATION#")]
    require(len(completions) == len(preparations) == len(publications) == 1, "Exactly one verified publication observation is required")
    completion, preparation, publication = completions[0], preparations[0], publications[0]
    proof = completion["result"]
    binding = preparation["binding"]
    require(
        preparation.get("operation_status") == "confirmed"
        and preparation.get("observation_generation") == 1
        and preparation.get("observation_history") == []
        and preparation.get("request_digest") == payload_digest(binding)
        and binding.get("identity") == identity
        and binding.get("request") == {"identity": identity, "operation": "repository-completion", "request_digest": None}
        and binding.get("repository_binding") == grant["repository_binding"]
        and preparation.get("result") == {**proof, "receipt_id": completion.get("receipt_id")}
        and completion.get("receipt_id") == payload_digest(proof)
        and completion.get("runtime_attempt_id") == task["runtime_attempt_id"]
        and completion.get("observation_expires_at") == preparation.get("observation_expires_at")
        and proof.get("status") == "verified"
        and proof.get("operations_digest") == binding.get("operations_digest")
        and proof.get("requirements") == binding.get("requirements")
        and publication.get("operation_status") == "confirmed"
        and publication.get("request_digest") == payload_digest(publication.get("binding"))
        and publication.get("request_digest") == proof.get("publication_receipt") == binding.get("publication_receipt"),
        "Original verified completion and publication differ",
    )
    observed = instant(completion["observation_expires_at"]) - timedelta(seconds=OBSERVATION_VALID_SECONDS)
    ledger = [row for prefix in ("MODEL#", "TOOL#") for row in operations if row["arrived_at"].startswith(prefix)]
    require(
        ledger
        and all(
            row.get("operation_status") == "confirmed" and row.get("scope") == task["scope"] and all(row.get(key) == task[key] for key in IDENTITY)
            for row in ledger
        ),
        "Every operation must have its original confirmed outcome",
    )
    before = [row for row in ledger if instant(row["completed_at"]) <= observed]
    after = [row for row in ledger if instant(row["completed_at"]) > observed]
    require(
        before and after and payload_digest(before) == proof["operations_digest"] and all(instant(row["claimed_at"]) >= observed for row in after),
        "The original verified operation snapshot cannot be reproduced",
    )
    require(
        all(row.get("tool") in READ_TOOLS and row.get("is_error") is False for row in after if row["arrived_at"].startswith("TOOL#")),
        "Post-completion work must contain only confirmed diagnostic reads",
    )
    models = [row for row in ledger if row["arrived_at"].startswith("MODEL#")]
    require(
        all(
            row.get("reservation_status") == "settled"
            and row.get("usage_logged") is True
            and row.get("provider_request_id")
            and row.get("pricing_decision", {}).get("confidence") == "verified"
            for row in models
        ),
        "Original model accounting is not settled",
    )
    meta = [row for row in validation if row["arrived_at"] == "META"]
    jobs = [row for row in validation if row["arrived_at"].startswith("VALIDATION#")]
    require(
        len(meta) == 1
        and len(validation) == len(jobs) + 1
        and jobs
        and meta[0].get("validation_closed_attempt") == task["runtime_attempt_id"]
        and not meta[0].get("validation_active_operation")
        and meta[0].get("scope") == task["scope"]
        and meta[0].get("generation") == task["generation"]
        and meta[0].get("validation_operation_count") == len(jobs)
        and all(
            job.get("phase") in {"completed", "cancelled"}
            and job.get("identity") == identity
            and job.get("request_digest") == payload_digest({"identity": identity, "request": job.get("request")})
            for job in jobs
        ),
        "Original validation execution is not closed",
    )
    models.sort(key=lambda row: (row["claimed_at"], row["completed_at"]))
    latest = models[-1]
    require(
        latest in after and all(instant(row["completed_at"]) <= instant(latest["completed_at"]) for row in ledger),
        "A final confirmed report after all tool work is required",
    )
    response = latest.get("responses_response") or {}
    require(
        response.get("status") == "completed" and not any(item.get("type") == "function_call" for item in response.get("output", [])),
        "The final model response is incomplete",
    )
    messages = [item for item in response["output"] if item.get("type") == "message"]
    require(
        len(messages) == 1 and messages[0].get("role") == "assistant" and messages[0].get("status") == "completed",
        "One confirmed final assistant report is required",
    )
    text = "".join(item["text"] for item in messages[0].get("content", []) if item.get("type") == "output_text")
    from src.tasks.command_routes import Report

    report = json.loads(text)
    Report.model_validate(report)
    require(not report.get("documents"), "Completion reconciliation does not publish new documents")
    artifacts = {item: None for item in task["input_payload"].get("artifact_ids", [])}
    for row in ledger:
        if row["arrived_at"].startswith("TOOL#") and row.get("is_error") is False:
            artifact = json.loads(row["content"]).get("artifact")
            if artifact:
                artifacts[artifact["artifact_id"]] = artifact["content_sha256"]
    refs = report["evidence_refs"]
    require(
        refs
        and len({ref["ref"] for ref in refs}) == len(refs)
        and all(ref == {"ref": ref["ref"], "source": "artifact", "artifact_id": ref["ref"]} and ref["ref"] in artifacts for ref in refs)
        and all(set(item["evidence_refs"]) <= {ref["ref"] for ref in refs} for item in report["findings"]),
        "Final report citations are not grounded in original artifacts",
    )
    return {
        "schema": SCHEMA,
        "task_id": task["task_id"],
        "task_state": "failed",
        "task_resumed": False,
        "original_completion_receipt": completion["receipt_id"],
        "operations_digest": payload_digest(ledger),
        "native_snapshot": payload_digest({"task": task, "grant": grant, "operations": operations, "validation": validation}),
        "report_turn_id": latest["turn_id"],
        "report_sha256": payload_digest(report),
        "report": report,
        "citation_artifacts": {ref["ref"]: artifacts[ref["ref"]] for ref in refs},
    }


def inspect(repository, task, grant, *, artifacts, validation_table):
    """Read native receipts and immutable citation bytes; no writes or live grant reuse."""
    require(validation_table and completion_policy(repository, task) == "validated-change", "Validated completion policy is required")
    operations = _inventory(repository, table=repository.table_name, partition=task_ops_partition(task["task_id"]))
    validation = _inventory(repository, table=validation_table, partition=task_partition(task["task_id"]))
    require(not TaskCommands(repository).commands(task["task_id"]), "Task commands prevent completion reconciliation")
    result = basis(task, grant, operations, validation)
    import hashlib

    for artifact_id, digest in result.pop("citation_artifacts").items():
        record = artifacts.load_artifact(artifact_id=artifact_id)
        require(
            record is not None
            and record.task_id == task["task_id"]
            and record.tenant_id == task["scope"]["tenant"]
            and record.owner_principal_id == task["scope"]["canonical_principal"]
            and record.version == 1
            and (digest is None or record.content_sha256 == digest),
            "Report artifact ownership or digest differs",
        )
        raw = artifacts.read_artifact(record=record)
        require(hashlib.sha256(raw).hexdigest() == record.content_sha256, "Report artifact bytes differ")
    require(
        repository.read_task(task["task_id"]) == task
        and repository._get_authority(grant["pk"], grant["sk"]) == grant
        and _inventory(repository, table=repository.table_name, partition=task_ops_partition(task["task_id"])) == operations
        and _inventory(repository, table=validation_table, partition=task_partition(task["task_id"])) == validation,
        "Completion reconciliation evidence changed during verification",
    )
    return result


async def verify_accounting(repository, *, task_id, snapshot, validation_table, budget=None):
    """Verify actual settled ledgers without reserving or changing any allowance."""

    def read():
        task = repository.read_task(task_id)
        grant = repository._get_authority("TENANT#" + task["scope"]["tenant"], f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}")
        evidence = {
            "task": task,
            "grant": grant,
            "operations": _inventory(repository, table=repository.table_name, partition=task_ops_partition(task_id)),
            "validation": _inventory(repository, table=validation_table, partition=task_partition(task_id)),
        }
        require(payload_digest(evidence) == snapshot, "Native completion evidence changed during accounting verification")
        require(not TaskCommands(repository).commands(task_id), "Task commands prevent completion reconciliation")
        return evidence

    evidence = await run_in_threadpool(read)
    task, grant = evidence["task"], evidence["grant"]
    reservation = task.get("budget_reservation")
    require(reservation, "Original Task admission accounting is unavailable")
    budget = budget or task_budget(repository)
    target = replace(budget._target(scope="task:" + task_id, cap=grant["limits"]["max_usd"]), entity_type="run")
    amount = Decimal(0)
    for row in evidence["operations"]:
        if row["arrived_at"].startswith("MODEL#"):
            cost = Decimal(str(row["pricing_decision"]["ledger_cost_usd"]))
            require(cost.is_finite() and cost >= 0, "Original model cost is invalid")
            await budget.verify_settlement(row["turn_id"], cost, [target])
            amount += cost
    await budget.verify_settlement(reservation["reservation_id"], amount, [_restore_target(value) for value in reservation["targets"]])
    await run_in_threadpool(read)
