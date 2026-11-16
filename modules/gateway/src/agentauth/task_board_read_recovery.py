"""Audited closure of an isolated, stopped board read with lost output.

The original unknown tool receipt is immutable and remains unusable as model
history. This maintenance path records only absence of a mutable tool effect;
it does not reconstruct output, replay work, settle money, or admit a successor.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import rfc8785

from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.artifact_retention import validate_retention_marker
from src.tasks.records import base_item, payload_digest, task_ops_partition, task_partition
from src.tasks.store import _serialize, _serialize_authority

CONTRACT = "task-board-read-lost-output-v1"
SOURCE_HASHES = {
    "worker/task_run_client.py": "e5fcb79d2296bf0c7129ec2a0023ceb0ba81bcb965835aac5d903a3103dd4bc8",
    "worker/task_codex_tools.py": "cfb475d3bb6bad6ef6b01802df58d845f6e9411379ca38c2f23eb859a37a161b",
    "gateway/internal_artifacts.py": "866f05744f714b75bfdaac3c84b287180d5ea28aada39ccdca73a3fe4b9a6dbc",
    "gateway/internal_board.py": "2ce34e95301c2d659af27cc4f2e33d15f1e59c9a87917babe55faa1bae0c50d0",
    "gateway/board.py": "0833f152bb3394eb5a1d17c8400e816c38037dd3ae377e64a9244ba0efeb24a2",
}
_IDENTITY = ("task_id", "invocation_id", "generation", "runtime_attempt_id", "scope")
_TASK_BASIS = (
    *_IDENTITY,
    "state",
    "child_exit",
    "queue_ack_status",
    "recovery_required",
    "terminal_event_id",
    "finalize_digest",
    "task_board",
    "artifact_ids",
    "result_artifact_ids",
    "committed_result_refs",
    "input_payload",
    "grant_digest",
)


def audit_key(call_id):
    return "BOARD_READ_RECOVERY#" + hashlib.sha256(call_id.encode()).hexdigest()


def _model_basis(model):
    # Accounting recovery may subsequently price/log/settle the same provider
    # response. Its identity, request, output and actual token usage may not change.
    fields = (
        *_IDENTITY,
        "event_id",
        "arrived_at",
        "turn_id",
        "request_digest",
        "model_id",
        "owner_token",
        "automatic_replay_permitted",
        "claimed_at",
        "completed_at",
        "operation_status",
        "handoff",
        "content",
        "responses_response",
        "stop_reason",
        "provider_request_id",
        "model_input_transport",
    )
    return {
        **{key: model.get(key) for key in fields},
        "usage": {key: value for key, value in (model.get("usage") or {}).items() if key != "estimated_usd"},
    }


def _basis(task, grant, operations, validation):
    from src.agentauth.task_recovery_eligibility import stopped_source_preparations

    preparations = stopped_source_preparations(task, grant, operations)
    models = [row for row in operations if row["arrived_at"].startswith("MODEL#")]
    tools = [row for row in operations if row["arrived_at"].startswith("TOOL#")]
    if len(models) != 1 or len(tools) != 1:
        raise ValueError("Recovery requires exactly one model call and one board read")
    model, tool = models[0], tools[0]
    if any(row["arrived_at"].startswith("PUBLICATION#") for row in operations):
        raise ValueError("Publication inventory must be empty")
    if any(
        row not in preparations
        and not row["arrived_at"].startswith(("MODEL#", "TOOL#", "SOURCE#", "BOARD_READ_RECOVERY#", "MODEL_ACCOUNTING_RECOVERY#"))
        for row in operations
    ):
        raise ValueError("Unsupported Task operation inventory")
    if any(any(row.get(key) != task.get(key) for key in _IDENTITY) for row in (model, tool)):
        raise ValueError("Operation identity differs from the stopped Task")
    if (
        tool.get("tool") != "task_board.read"
        or tool.get("operation_status") != "unknown"
        or tool.get("content") is not None
        or tool.get("automatic_replay_permitted") is not False
        or tool.get("is_error") is not False
    ):
        raise ValueError("Only the original unknown board read with no output can be closed")
    if (
        model.get("operation_status") != "confirmed"
        or model.get("handoff") != "confirmed"
        or not model.get("provider_request_id")
        or not isinstance(model.get("usage"), dict)
        or model.get("turn_id") != tool.get("turn_id")
    ):
        raise ValueError("The original provider response is not confirmed")
    calls = [call for call in (model.get("responses_response") or {}).get("output", []) if call.get("type") == "function_call"]
    if len(calls) != 1 or any(
        calls[0].get(key) != value
        for key, value in {
            "call_id": tool.get("call_id"),
            "namespace": "mcp__adp",
            "name": codex_tool_name("task_board.read"),
        }.items()
    ):
        raise ValueError("Board read does not match the serial confirmed model call")
    arguments = json.loads(tool["arguments_json"])
    if (
        not isinstance(arguments, dict)
        or set(arguments) != {"offset", "limit"}
        or type(arguments["offset"]) is not int
        or arguments["offset"] != 0
        or type(arguments["limit"]) is not int
        or arguments["limit"] != 32
        or rfc8785.dumps(arguments).decode() != tool["arguments_json"]
        or rfc8785.dumps(json.loads(calls[0]["arguments"])) != rfc8785.dumps(arguments)
    ):
        raise ValueError("Only the original bounded first board page can be closed")
    binding = {key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    if (
        tool.get("request_digest") != payload_digest(binding)
        or tool.get("arrived_at") != "TOOL#" + hashlib.sha256(tool["call_id"].encode()).hexdigest()
    ):
        raise ValueError("Original tool receipt binding differs")
    board = task.get("task_board") or {}
    if (
        board.get("revision") != 1
        or not board.get("items")
        or any(item.get("status") != "pending" or item.get("activity") or item.get("evidence_refs") for item in board["items"])
        or task.get("result_artifact_ids")
        or task.get("committed_result_refs")
    ):
        raise ValueError("The original board or result inventory changed")
    if (
        len(validation) != 1
        or validation[0].get("arrived_at") != "META"
        or any(validation[0].get(key) != task.get(key) for key in ("scope", "generation", "runtime_attempt_id"))
        or validation[0].get("validation_closed_attempt") != task["runtime_attempt_id"]
        or validation[0].get("validation_active_operation")
        or validation[0].get("validation_operation_count", 0) != 0
    ):
        raise ValueError("Exact empty validation closure is required")
    if (
        task.get("state") != "failed"
        or task.get("recovery_required") is not False
        or task.get("queue_ack_status") != "confirmed"
        or (task.get("child_exit") or {}).get("confirmed") is not True
        or not task.get("terminal_event_id")
        or not task.get("finalize_digest")
        or grant.get("execution_capacity_released") is not True
        or any(grant.get(key) != task.get(key) for key in _IDENTITY[:-1])
    ):
        raise ValueError("Exact failed Task stop and capacity release are required")
    if "artifact_retention" in task and validate_retention_marker(task)["status"] != "complete":
        raise ValueError("Terminal artifact retention must be complete")
    tools = (grant.get("harness") or {}).get("tools", [])
    admitted = [entry for entry in tools if entry.get("permission") == "task_board.read"]
    if (
        "task_board.read" not in task.get("tool_grants", [])
        or "task_board.read" not in grant.get("tool_grants", [])
        or len(admitted) != 1
        or admitted[0].get("definition", {}).get("name") != codex_tool_name("task_board.read")
        or any(not grant.get(key) for key in ("workload_uid", "workload_name", "workload_namespace"))
    ):
        raise ValueError("Exact admitted tool and historical worker binding are required")
    return {
        "task": {key: task.get(key) for key in _TASK_BASIS},
        "grant_sha256": payload_digest(grant),
        "tool": tool,
        "model": _model_basis(model),
        "sources": [row for row in operations if row["arrived_at"].startswith("SOURCE#")],
        **({"source_preparations": preparations} if preparations else {}),
        "validation": validation,
        "workload": {key: grant["workload_" + key] for key in ("uid", "name", "namespace")},
    }


def _read(repository, task_id, validation_table):
    from src.agentauth.task_recovery_eligibility import _inventory

    task = repository.read_task(task_id)
    if not task:
        raise ValueError("Task is unavailable")
    grant = repository._get_authority("TENANT#" + task["scope"]["tenant"], f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}")
    if not grant:
        raise ValueError("Task grant is unavailable")
    operations = _inventory(repository, table=repository.table_name, partition=task_ops_partition(task_id))
    validation = _inventory(repository, table=validation_table, partition=task_partition(task_id))
    return task, grant, operations, validation


def validate_proof(proof, basis):
    """Only a trusted reader can establish image/log provenance for these bytes."""
    if (
        proof.get("contract") != CONTRACT
        or proof.get("sources") != SOURCE_HASHES
        or proof.get("basis_sha256") != payload_digest(basis)
        or proof.get("mutable_effect") != "none"
        or proof.get("output") != "unavailable"
        or proof.get("replay_permitted") is not False
        or not proof.get("image_provenance")
        or not proof.get("request_evidence")
    ):
        raise ValueError("Independent canonical implementation and read evidence are required")


def has_read_closure(*, task, grant, operations, validation, tool):
    """Read-only exception for successor admission; never used by runtime history."""
    try:
        audits = [row for row in operations if row["arrived_at"].startswith("BOARD_READ_RECOVERY#")]
        if len(audits) != 1:
            return False
        audit = audits[0]
        plan = audit["plan"]
        basis = _basis(task, grant, operations, validation)
        if (
            audit.get("arrived_at") != audit_key(tool["call_id"])
            or audit.get("phase") != "complete"
            or audit.get("scope") != task["scope"]
            or audit.get("snapshot") != payload_digest(plan)
            or plan.get("basis") != basis
            or basis["tool"] != tool
        ):
            return False
        validate_proof(plan["proof"], basis)
        return True
    except (KeyError, ValueError, TypeError):
        return False


def _condition(row, *, key_fields, serializer=_serialize):
    names, values, clauses = {}, {}, []
    guarded = set()
    if "state" in row:
        guarded.update(("artifact_retention", "result_artifact_ids", "committed_result_refs"))
    if row.get("arrived_at", "").startswith("MODEL#"):
        guarded.update(("usage_logged", "accounting_recovery", "pre_send_recovery"))
    if "validation_closed_attempt" in row:
        guarded.update(("validation_active_operation", "validation_operation_count"))
    for index, key in enumerate(sorted((set(row) | guarded) - set(key_fields))):
        name, value = f"#f{index}", f":v{index}"
        names[name] = key
        if key in row:
            values[value] = row[key]
            clauses.append(f"{name} = {value}")
        else:
            clauses.append(f"attribute_not_exists({name})")
    return {"ConditionExpression": " AND ".join(clauses), "ExpressionAttributeNames": names, "ExpressionAttributeValues": serializer(values)}


async def reconcile_board_read(repository, *, task_id, validation_table, evidence, reason, apply=False, expected_snapshot=None):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or (apply and not expected_snapshot):
        raise ValueError("A reason and an exact reviewed apply snapshot are required")
    context = _read(repository, task_id, validation_table)
    task, grant, operations, validation = context
    basis = _basis(*context)
    tool = basis["tool"]
    prior = [row for row in operations if row["arrived_at"] == audit_key(tool["call_id"])]
    if prior:
        if not has_read_closure(task=task, grant=grant, operations=operations, validation=validation, tool=tool):
            raise ValueError("Stored read closure differs from current immutable evidence")
        return {"status": "complete", "snapshot": prior[0]["snapshot"], "task_resumed": False, "tool_output_available": False}
    proof = await evidence.read(basis)
    validate_proof(proof, basis)
    plan = {"basis": basis, "proof": proof, "task_version": task["version"], "inventory_sha256": payload_digest(operations), "reason": reason}
    snapshot = payload_digest(plan)
    if not apply:
        return {"status": "review", "snapshot": snapshot, "plan": plan, "task_resumed": False, "tool_output_available": False}
    if snapshot != expected_snapshot:
        raise ValueError("Recovery snapshot changed; review a fresh preview")
    if _read(repository, task_id, validation_table) != context:
        raise ValueError("Complete native inventory changed before read closure")
    audit = base_item(partition=task_ops_partition(task_id), sort_key=audit_key(tool["call_id"]), record_type="TASK_OPS", scope=task["scope"]) | {
        "phase": "complete",
        "snapshot": snapshot,
        "plan": plan,
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    checks = []
    for table, row, keys, serializer in [
        (repository.table_name, task, ("event_id", "arrived_at"), _serialize),
        (repository.authority_table_name, grant, ("pk", "sk"), _serialize_authority),
        (validation_table, validation[0], ("event_id", "arrived_at"), _serialize),
        *[(repository.table_name, row, ("event_id", "arrived_at"), _serialize) for row in operations],
    ]:
        checks.append(
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": serializer({key: row[key] for key in keys}),
                    **_condition(row, key_fields=keys, serializer=serializer),
                }
            }
        )
    repository._client.transact_write_items(
        TransactItems=[
            {"Put": {"TableName": repository.table_name, "Item": _serialize(audit), "ConditionExpression": "attribute_not_exists(event_id)"}},
            *checks,
        ]
    )
    after = _read(repository, task_id, validation_table)
    if not has_read_closure(task=after[0], grant=after[1], operations=after[2], validation=after[3], tool=tool):
        raise ValueError("Committed read closure could not be verified")
    return {"status": "complete", "snapshot": snapshot, "task_resumed": False, "tool_output_available": False}
