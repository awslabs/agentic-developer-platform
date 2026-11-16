"""Append-only historical stopped-publication audit for a distinct native successor.

The failed Task and its unknown receipts remain immutable and non-replayable.
This classification does not prove no provider effect, or successful publication.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime

import rfc8785

from src.agentauth.task_board_read_recovery import _condition
from src.agentauth.task_board_read_recovery import _read as read_native
from src.agentauth.task_board_update_recovery import _owner
from src.agentauth.task_publication_visibility import validate_visibility
from src.agentauth.task_repository_policy import validate_frozen_repository
from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.artifact_retention import validate_retention_marker
from src.tasks.records import (
    base_item,
    event_sort_key,
    payload_digest,
    task_artifact_partition,
    task_events_partition,
    task_ops_partition,
    task_partition,
)
from src.tasks.store import _protected_grant_digest, _serialize, _serialize_authority

CONTRACT = "task-stopped-publication-successor-v1"
CLASSIFICATION = "stopped_without_visible_publication"
MODE = "reviewed_historical_synchronous_contract"
SOURCE_HASHES = {
    "app/src/agentauth/task_background.py": "d07c400c735c2d2c186c9b2934cf26c2119ff7ecd594edd7ecf2cca25f727e33",
    "app/src/agentauth/task_repository_scope.py": "aca9d76eb2d4ee1a2765221e731bd62ee4312193b291780b0a1effa289d79328",
    "app/src/agentauth/task_repository_source.py": "0867fe6ee0d614baec27edf2cf1185d08fac6eedbf8e8514c4b5d9b952cde879",
    "app/src/agentauth/github_operation_service.py": "7e8731ca5eddeeffb94e35d0c437df090eaaa1ed07cb7e5fe7d4a73fb4022b4c",
    "app/src/agentauth/task_tool_receipts.py": "53fa4480b3e6eb7e87490c20f1e062461e8817c81f1b422a9ce027a91e4663c0",
    "app/src/agentauth/task_repository_policy.py": "7fae7e004cf4cfb39144f9f2dd71235322bf9d82d43161d323bad3c60a2b8dc3",
    "app/src/agentauth/task_publication_service.py": "91720b50604d8acddb19edc7d0de38eda9a24a318f36709aa9ff056ca2d0f251",
    "app/src/agentauth/task_publication_background.py": "a790dc1d943909a99967597a8a41b6ff79d5c460e97231ee62c3db5e8e99010b",
    "app/src/agentauth/task_repository_publication.py": "147d9d811159ac29a882819d19b88b4f138c4b41b92c334fb14b5e65a47a994c",
    "app/src/agentauth/github_provider.py": "e0609079f74a99b44f7a236bc12f92d2bb411776a5fc933bc1f59f322c339a0d",
    "app/src/agentauth/task_tool_routes.py": "2f564d86e9fce2b18b10534b071cbeb94650e30db70bdd0b413031b6f1da07f4",
}
AUDIT_KEY = "PUBLICATION_RECOVERY#v1"
IDENTITY = ("task_id", "invocation_id", "generation", "runtime_attempt_id")
DIGEST = re.compile(r"[a-f0-9]{64}")


def instant(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", value):
        raise ValueError("Historical UTC time fence is invalid")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _history(repository, task_id):
    from src.agentauth.task_recovery_eligibility import _inventory

    return _inventory(repository, table=repository.table_name, partition=task_events_partition(task_id))


def _artifact(repository, operations):
    publications = [row for row in operations if row.get("arrived_at", "").startswith("PUBLICATION#")]
    if len(publications) != 1:
        raise ValueError("Exactly one original publication is required")
    return repository._get(task_artifact_partition(publications[0]["binding"]["artifact_id"]), "META")


def _read(repository, task_id, validation_table):
    native = read_native(repository, task_id, validation_table)
    return (*native, _history(repository, task_id), _artifact(repository, native[2]))


def _basis(task, grant, operations, validation, events, artifact, *, now=None):
    return _stopped_basis(
        task,
        grant,
        operations,
        validation,
        events,
        artifact,
        now=now,
        contract=CONTRACT,
        audit_key=AUDIT_KEY,
    )


def _stopped_basis(task, grant, operations, validation, events, artifact, *, contract, audit_key, diagnostic_validator=None, now=None):
    """Shared immutable native checks; each caller supplies its fixed contract."""
    from src.agentauth.task_recovery_eligibility import stopped_source_preparations

    identity = {key: task[key] for key in IDENTITY} | task["scope"]
    if (
        task.get("state") != "failed"
        or task.get("recovery_required") is not False
        or task.get("queue_ack_status") != "confirmed"
        or task.get("child_exit", {}).get("confirmed") is not True
        or not task.get("terminal_event_id")
        or not DIGEST.fullmatch(task.get("finalize_digest", ""))
        or type(task.get("version")) is not int
        or grant.get("execution_capacity_released") is not True
        or any(grant.get(key) != value for key, value in identity.items())
        or grant.get("pk") != "TENANT#" + identity["tenant"]
        or grant.get("sk") != f"TASK_RUN#{identity['invocation_id']}#GEN#{identity['generation']:010d}"
        or task.get("committed_result_refs")
        or _protected_grant_digest(grant) != task.get("grant_digest")
    ):
        raise ValueError("Exact stopped failed Task and released grant are required")
    if "artifact_retention" in task and validate_retention_marker(task)["status"] != "complete":
        raise ValueError("Terminal artifact retention is incomplete")
    frozen = grant["repository_binding"]
    validate_frozen_repository(frozen)
    binding = frozen["binding"]
    if binding["provider"] != "github" or not binding.get("source_revision"):
        raise ValueError("An exact frozen GitHub source is required")
    preparations = stopped_source_preparations(task, grant, operations, now=now)
    if any(row["operation_status"] != "confirmed" for row in preparations):
        raise ValueError("Source preparation must be confirmed")
    original = [row for row in operations if row["arrived_at"] != audit_key]
    if any(row not in preparations and not row["arrived_at"].startswith(("MODEL#", "TOOL#", "SOURCE#", "PUBLICATION#")) for row in original):
        raise ValueError("Unsupported operation or completion inventory")
    publications = [row for row in original if row["arrived_at"].startswith("PUBLICATION#")]
    if len(publications) != 1:
        raise ValueError("Exactly one publication is required")
    publication = publications[0]
    required = {
        "event_id",
        "arrived_at",
        "record_type",
        "schema_version",
        "binding",
        "request_digest",
        "operation_status",
        "automatic_replay_permitted",
        "owner_token",
        "deadline_at",
        "worker_authorized_until",
    }
    if diagnostic_validator is not None:
        required.add("failure_diagnostic")
    if (
        set(publication) != required
        or publication["event_id"] != task_ops_partition(task["task_id"])
        or publication["arrived_at"] != "PUBLICATION#v1"
        or publication["record_type"] != "TASK_PUBLICATION"
        or publication["schema_version"] != "1.0"
        or publication["operation_status"] != "unknown"
        or publication["automatic_replay_permitted"] is not False
        or publication["request_digest"] != payload_digest(publication["binding"])
    ):
        # Prospective failure diagnostics, pending receipts and unexpected provider
        # statuses cannot enter this exact historical source contract.
        raise ValueError("Only an untouched historical unknown publication is supported")
    if diagnostic_validator is not None:
        diagnostic_validator(publication["failure_diagnostic"])
    _owner(publication["owner_token"])
    deadline, authorized = instant(publication["deadline_at"]), instant(publication["worker_authorized_until"])
    if not authorized <= deadline < (now or datetime.now(UTC)):
        raise ValueError("Original publisher proof or liveness remains active")
    intent = publication["binding"]
    if (
        set(intent) != {"identity", "repository_binding", "artifact_id", "artifact_digest", "commit", "title", "body"}
        or intent["identity"] != identity
        or intent["repository_binding"] != frozen
    ):
        raise ValueError("Publication identity or frozen repository differs")
    source_binding = {"identity": identity, "repository_binding": frozen}
    sources = [row for row in original if row["arrived_at"].startswith("SOURCE#")]
    if (
        len(sources) != 1
        or sources[0].get("binding") != source_binding
        or sources[0].get("arrived_at") != "SOURCE#" + payload_digest(source_binding)
        or sources[0].get("commit") != binding["source_revision"]
    ):
        raise ValueError("Exact original source receipt is required")
    models = [row for row in original if row["arrived_at"].startswith("MODEL#")]
    tools = [row for row in original if row["arrived_at"].startswith("TOOL#")]
    unresolved = [row for row in models + tools if row.get("operation_status") != "confirmed"]
    if len(unresolved) != 1:
        raise ValueError("Exactly one unknown change tool is required")
    tool = unresolved[0]
    if (
        tool.get("tool") != "change.create"
        or tool.get("operation_status") != "unknown"
        or tool.get("content") is not None
        or tool.get("is_error") is not False
        or tool.get("automatic_replay_permitted") is not False
    ):
        raise ValueError("Original unknown change output must remain unavailable")
    for row in models + tools:
        if any(row.get(key) != task.get(key) for key in (*IDENTITY, "scope")) or row.get("event_id") != task_ops_partition(task["task_id"]):
            raise ValueError("Operation belongs to another Task or attempt")
        _owner(row["owner_token"])
        if not instant(row["claimed_at"]) <= instant(row["completed_at"]) <= instant(tool["completed_at"]):
            raise ValueError("Operation is not stopped before the final change call")
    for model in models:
        if (
            model.get("handoff") != "confirmed"
            or not model.get("provider_request_id")
            or not isinstance(model.get("usage"), dict)
            or model.get("reservation_status") not in {"settled", "not_reserved"}
            or model.get("usage_logged") is not True
            or model.get("pricing_decision", {}).get("confidence") != "verified"
        ):
            raise ValueError("Every model operation requires confirmed native accounting")
    matched = [row for row in models if row.get("turn_id") == tool.get("turn_id")]
    if len(matched) != 1 or matched[0]["arrived_at"] != "MODEL#" + tool["turn_id"]:
        raise ValueError("Original model is not singular")
    model = matched[0]
    calls = [call for call in model.get("responses_response", {}).get("output", []) if call.get("type") == "function_call"]
    args = json.loads(tool["arguments_json"])
    if (
        len(calls) != 1
        or calls[0].get("call_id") != tool.get("call_id")
        or calls[0].get("namespace") != "mcp__adp"
        or calls[0].get("name") != codex_tool_name("change.create")
        or set(args) != {"body", "commit", "title"}
        or any(args[key] != intent[key] for key in args)
        or rfc8785.dumps(args).decode() != tool["arguments_json"]
        or rfc8785.dumps(json.loads(calls[0]["arguments"])) != rfc8785.dumps(args)
        or tool["arrived_at"] != "TOOL#" + hashlib.sha256(tool["call_id"].encode()).hexdigest()
        or tool.get("request_digest")
        != payload_digest(
            {key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        )
    ):
        raise ValueError("Exact serial model, tool and publication intent differ")
    if not events or len(events) != task.get("event_sequence"):
        raise ValueError("Native event inventory is incomplete")
    for number, event in enumerate(events, 1):
        if (
            event.get("sequence") != number
            or event.get("arrived_at") != event_sort_key(number)
            or event.get("task_event_id") != f"{task['task_id']}:{number}"
            or event.get("event_id") != task_events_partition(task["task_id"])
            or any(event.get(key) != task[key] for key in (*IDENTITY[:3], "scope"))
            or event.get("runtime_attempt_id") not in (None, task["runtime_attempt_id"])
        ):
            raise ValueError("Native event identity or sequence differs")
    terminal = events[-1]
    if (
        terminal.get("type") != "task.failed"
        or terminal.get("task_event_id") != task["terminal_event_id"]
        or terminal.get("runtime_attempt_id") != task["runtime_attempt_id"]
        or terminal.get("data", {}).get("status") != "failed"
    ):
        raise ValueError("Native terminal event differs")
    if (
        not instant(model["completed_at"])
        <= instant(tool["claimed_at"])
        <= instant(tool["completed_at"])
        <= instant(task["child_exit"]["stopped_at"])
        <= instant(terminal["timestamp"])
    ):
        raise ValueError("Model, tool and native stop time fences differ")
    native = [row for row in validation if row.get("arrived_at") == "META"]
    jobs = [row for row in validation if row.get("arrived_at", "").startswith("VALIDATION#")]
    if (
        len(native) != 1
        or len(validation) != 1 + len(jobs)
        or not 1 <= len(jobs) <= 32
        or any(native[0].get(key) != task.get(key) for key in ("scope", "generation", "runtime_attempt_id"))
        or native[0].get("event_id") != task_partition(task["task_id"])
        or native[0].get("validation_closed_attempt") != task["runtime_attempt_id"]
        or native[0].get("validation_active_operation")
        or native[0].get("validation_operation_count") != len(jobs)
    ):
        raise ValueError("Complete closed validation inventory is required")
    for job in jobs:
        if (
            job.get("identity") != identity
            or job.get("event_id") != task_partition(task["task_id"])
            or job.get("arrived_at") != "VALIDATION#" + job.get("operation_id", "")
            or job.get("phase") != "completed"
            or job.get("request_digest") != payload_digest({"identity": identity, "request": job.get("request")})
            or job.get("result_digest") != payload_digest(job.get("result"))
        ):
            raise ValueError("Validation job lacks its exact completed native result")
    if (
        not artifact
        or artifact.get("event_id") != task_artifact_partition(intent["artifact_id"])
        or artifact.get("arrived_at") != "META"
        or artifact.get("artifact_id") != intent["artifact_id"]
        or artifact.get("content_sha256") != intent["artifact_digest"]
        or artifact.get("scope") != task["scope"]
        or artifact.get("task_id") != task["task_id"]
        or artifact.get("version") != 1
        or artifact.get("binding_state") != "bound"
        or artifact.get("content_type") != "application/json"
        or type(artifact.get("size_bytes")) is not int
        or not 0 < artifact["size_bytes"] <= 262144
    ):
        raise ValueError("Exact retained publication manifest metadata is required")
    if any(
        permission not in task.get("tool_grants", []) or permission not in grant.get("tool_grants", [])
        for permission in ("repository.read", "repository.write", "validation.run", "change.create")
    ) or any(not grant.get("workload_" + key) for key in ("uid", "name", "namespace")):
        raise ValueError("Exact admitted publication authority and worker are required")
    return {
        "contract": contract,
        "identity": identity,
        "task": {key: task[key] for key in (*IDENTITY, "scope", "version", "state", "child_exit", "terminal_event_id")},
        "task_sha256": payload_digest(task),
        "grant_sha256": payload_digest(grant),
        "publication": publication,
        "tool": tool,
        "model_key": model["arrived_at"],
        "model_sha256": payload_digest(model),
        "operation_count": len(original),
        "operations_sha256": payload_digest(original),
        "validation_count": len(validation),
        "validation_sha256": payload_digest(validation),
        "event_count": len(events),
        "events_sha256": payload_digest(events),
        "artifact_sha256": payload_digest(artifact),
        "workload": {key: grant["workload_" + key] for key in ("uid", "name", "namespace")},
    }


def validate_proof(proof, basis):
    if (
        proof.get("contract") != CONTRACT
        or proof.get("mode") != MODE
        or proof.get("classification") != CLASSIFICATION
        or proof.get("basis_sha256") != payload_digest(basis)
        or proof.get("sources") != SOURCE_HASHES
        or proof.get("provider_http_status") is not None
        or "provider_http_status" not in proof
        or proof.get("no_effect_proven") is not False
        or proof.get("replay_permitted") is not False
        or proof.get("output") != "unavailable"
        or proof.get("publisher", {}).get("exception_type") != "OperationRefusedError"
        or proof.get("publisher", {}).get("operation_key") != "publication:" + basis["publication"]["request_digest"]
        or proof.get("image_provenance", {}).get("sources") != SOURCE_HASHES
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", proof.get("image_provenance", {}).get("manifest_sha256", ""))
        or proof.get("manifest_sha256") != basis["publication"]["binding"]["artifact_digest"]
    ):
        raise ValueError("Trusted historical serial-publisher evidence is required")
    stopped = instant(proof["publisher"]["stopped_at"])
    if not instant(basis["tool"]["claimed_at"]) <= stopped <= instant(basis["tool"]["completed_at"]) or stopped >= instant(
        basis["publication"]["deadline_at"]
    ):
        raise ValueError("Publisher completion callback is outside its original tool window")


def publication_closure(*, repository, task, grant, operations, validation, tool):
    """Return a validated separate audit, never a runtime result or replay grant."""
    return _closure(
        repository=repository,
        task=task,
        grant=grant,
        operations=operations,
        validation=validation,
        tool=tool,
        audit_key=AUDIT_KEY,
        basis_reader=_basis,
        proof_validator=validate_proof,
    )


def _closure(*, repository, task, grant, operations, validation, tool, audit_key, basis_reader, proof_validator):
    try:
        audits = [row for row in operations if row["arrived_at"].startswith("PUBLICATION_RECOVERY#")]
        if len(audits) != 1:
            return None
        audit = audits[0]
        basis = basis_reader(task, grant, operations, validation, _history(repository, task["task_id"]), _artifact(repository, operations))
        plan = audit["plan"]
        if (
            audit.get("event_id") != task_ops_partition(task["task_id"])
            or audit.get("arrived_at") != audit_key
            or audit.get("record_type") != "TASK_OPS"
            or audit.get("schema_version") != "1.0"
            or audit.get("phase") != "complete"
            or audit.get("scope") != task["scope"]
            or audit.get("snapshot") != payload_digest(plan)
            or plan.get("basis") != basis
            or basis["tool"] != tool
        ):
            return None
        proof_validator(plan["proof"], basis)
        validate_visibility(plan["visibility"], task_id=task["task_id"], frozen=grant["repository_binding"])
        return audit
    except (KeyError, ValueError, TypeError, AttributeError, IndexError):
        return None


async def _settlement(repository, task, grant, operations, budget=None):
    from dataclasses import replace
    from decimal import Decimal

    from src.agentauth.task_budget import _restore_target, task_budget

    budget = budget or task_budget(repository)
    reservation = task["budget_reservation"]
    amount = Decimal(0)
    for row in operations:
        if not row["arrived_at"].startswith("MODEL#"):
            continue
        cost = Decimal(str(row["pricing_decision"]["ledger_cost_usd"]))
        if not cost.is_finite() or cost < 0:
            raise ValueError("Native model cost is invalid")
        amount += cost
        if row["reservation_status"] != "not_reserved":
            target = replace(budget._target(scope="task:" + task["task_id"], cap=grant["limits"]["max_usd"]), entity_type="run")
            await budget.verify_settlement(row["turn_id"], cost, [target])
    await budget.verify_settlement(reservation["reservation_id"], amount, [_restore_target(value) for value in reservation["targets"]])
    return {"reservation_id": reservation["reservation_id"], "priced_total_usd": str(amount)}


async def reconcile_publication(
    repository, *, task_id, validation_table, evidence, visibility, reason, apply=False, expected_snapshot=None, budget=None
):
    return await _reconcile_publication(
        repository,
        task_id=task_id,
        validation_table=validation_table,
        evidence=evidence,
        visibility=visibility,
        reason=reason,
        apply=apply,
        expected_snapshot=expected_snapshot,
        budget=budget,
        audit_key=AUDIT_KEY,
        classification=CLASSIFICATION,
        basis_reader=_basis,
        proof_validator=validate_proof,
        closure_reader=publication_closure,
        diagnostic_present=False,
    )


async def _reconcile_publication(
    repository,
    *,
    task_id,
    validation_table,
    evidence,
    visibility,
    reason,
    apply,
    expected_snapshot,
    budget,
    audit_key,
    classification,
    basis_reader,
    proof_validator,
    closure_reader,
    diagnostic_present,
):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or (apply and not expected_snapshot):
        raise ValueError("A reason and exact reviewed apply snapshot are required")
    context = _read(repository, task_id, validation_table)
    task, grant, operations, validation, events, artifact = context
    basis = basis_reader(*context)
    settlement = await _settlement(repository, task, grant, operations, budget)
    fresh = await visibility(basis)
    validate_visibility(fresh, task_id=task_id, frozen=grant["repository_binding"])
    prior = [row for row in operations if row["arrived_at"] == audit_key]
    if prior:
        if not closure_reader(repository=repository, task=task, grant=grant, operations=operations, validation=validation, tool=basis["tool"]):
            raise ValueError("Stored publication audit differs from immutable native evidence")
        if apply and expected_snapshot != prior[0]["snapshot"]:
            raise ValueError("Apply snapshot differs from the stored audit")
        if _read(repository, task_id, validation_table) != context:
            raise ValueError("Native inventory changed during observation")
        return {
            "status": "complete",
            "snapshot": prior[0]["snapshot"],
            "classification": classification,
            "task_resumed": False,
            "tool_output_available": False,
        }
    proof = await evidence.read(basis)
    proof_validator(proof, basis)
    # Historical image verification may take minutes. Observe current provider
    # authority/state again afterwards, including during preview and every apply.
    fresh = await visibility(basis)
    validate_visibility(fresh, task_id=task_id, frozen=grant["repository_binding"])
    plan = {"basis": basis, "proof": proof, "visibility": fresh, "settlement": settlement, "reason": reason}
    snapshot = payload_digest(plan)
    if _read(repository, task_id, validation_table) != context:
        raise ValueError("Complete native inventory changed during verification")
    result = {"status": "review", "snapshot": snapshot, "classification": classification, "task_resumed": False, "tool_output_available": False}
    if not apply:
        return {**result, "plan": plan}
    if snapshot != expected_snapshot:
        raise ValueError("Recovery snapshot changed; review a fresh preview")
    audit = base_item(partition=task_ops_partition(task_id), sort_key=audit_key, record_type="TASK_OPS", scope=task["scope"]) | {
        "phase": "complete",
        "snapshot": snapshot,
        "plan": plan,
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if len(rfc8785.dumps(audit)) > 131072:
        raise ValueError("Compact audit exceeds bound")
    model = next(row for row in operations if row["arrived_at"] == basis["model_key"])
    selected = [
        (repository.table_name, task, ("event_id", "arrived_at"), _serialize),
        (repository.authority_table_name, grant, ("pk", "sk"), _serialize_authority),
        *[(validation_table, row, ("event_id", "arrived_at"), _serialize) for row in validation],
        *[
            (repository.table_name, row, ("event_id", "arrived_at"), _serialize)
            for row in (basis["publication"], basis["tool"], model, events[-1], artifact)
        ],
    ]
    checks = []
    for table, row, keys, serializer in selected:
        condition = _condition(row, key_fields=keys, serializer=serializer)
        if row is basis["publication"]:
            condition["ConditionExpression"] += " AND attribute_not_exists(#result)"
            condition["ExpressionAttributeNames"]["#result"] = "result"
            if not diagnostic_present:
                condition["ConditionExpression"] += " AND attribute_not_exists(#diagnostic)"
                condition["ExpressionAttributeNames"]["#diagnostic"] = "failure_diagnostic"
            # For prospective receipts _condition already compares the exact
            # diagnostic map, including every field, in the same transaction.
        checks.append({"ConditionCheck": {"TableName": table, "Key": serializer({key: row[key] for key in keys}), **condition}})
    # The terminal Task/version fence prevents future authority and catches late
    # native accounting. Complete inventories are reread, not truncated to the
    # 100-operation Dynamo transaction limit.
    repository._client.transact_write_items(
        TransactItems=[
            {"Put": {"TableName": repository.table_name, "Item": _serialize(audit), "ConditionExpression": "attribute_not_exists(event_id)"}},
            *checks,
        ]
    )
    after = _read(repository, task_id, validation_table)
    if not closure_reader(repository=repository, task=after[0], grant=after[1], operations=after[2], validation=after[3], tool=basis["tool"]):
        raise ValueError("Committed publication audit could not be verified")
    return {**result, "status": "complete"}
