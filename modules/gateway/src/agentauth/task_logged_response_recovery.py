"""Reconcile a stopped Task's logged, metered token-limit response exactly once.

Operator maintenance only: the trusted evidence adapter reads original AWS logs.
No provider dispatch, Task resume, policy write or executable partial output.
The unknown receipt is retained in an audit before normal usage writers run.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from pricing_policy.policy import normalize_usage, verify_pricing_decision
from src.agentauth.task_board_read_recovery import _condition, _read
from src.agentauth.task_budget import _restore_target
from src.agentauth.task_model_accounting_recovery import _SETTLE_POSITIVE, _bounded_transaction, _checks, _verify_meters
from src.agentauth.task_model_pre_send_recovery import _targets
from src.agentauth.task_recovery_eligibility import stopped_source_preparations
from src.agentauth.task_responses_contract import token_limit_result
from src.tasks.artifact_retention import validate_retention_marker
from src.tasks.records import base_item, payload_digest, task_ops_partition, task_partition
from src.tasks.store import _serialize

CONTRACT = "task-logged-token-limit-recovery/v1"


def _unreconciled(operation):
    if (
        operation.get("operation_status") != "unknown"
        or operation.get("handoff") != "unknown"
        or operation.get("reservation_status") != "unknown"
        or operation.get("usage") is not None
        or operation.get("automatic_replay_permitted") is not False
        or operation.get("error_code") != "model_outcome_unknown"
        or operation.get("usage_logged") not in (None, False)
        or any(operation.get(k) is not None for k in ("provider_request_id", "pricing_decision", "responses_response", "content"))
    ):
        raise ValueError("Only an unresolved model outcome without prior usage may be reconciled")


def validate_logged_response(operation, grant, event, request, *, account, region):
    """Called by the trusted AWS reader, never against caller-authored output."""
    model = operation["model_id"]
    expected_model = "us." + model
    controls = {"model": expected_model, "stream": False, "store": False, "include": ["reasoning.encrypted_content"]}
    if (
        event.get("accountId") != account
        or event.get("region") != region
        or event.get("operation") != "Responses"
        or event.get("modelId") != f"arn:aws:bedrock:{region}:{account}:inference-profile/{expected_model}"
        or any(request.get(key) != value for key, value in controls.items())
        or event.get("timestamp") != operation["claimed_at"]
        or not event.get("requestId")
        or grant["model_binding"].get("transport") != "openai_responses"
        or grant["model_binding"].get("model_id") != model
    ):
        raise ValueError("Logged provider identity, route or request controls differ")
    native_request = {key: value for key, value in request.items() if key not in controls}
    if payload_digest(native_request) != operation["request_digest"]:
        raise ValueError("Logged request differs from the native operation digest")
    response = event["output"]["outputBodyJson"]
    if response.get("model") != expected_model or response.get("max_output_tokens") != native_request["max_output_tokens"]:
        raise ValueError("Logged response model or output bound differs")
    result = token_limit_result(response, requested_max=native_request["max_output_tokens"])
    if result is None:
        raise ValueError("Only an exact logged token-limit outcome is supported")
    usage = result["usage"]
    cached = usage.get("input_tokens_details", {})
    logged_input = event["input"]
    if (
        event["output"].get("outputTokenCount") != usage["output_tokens"]
        or logged_input.get("cacheReadInputTokenCount", 0) != cached.get("cached_tokens", 0)
        or logged_input.get("cacheWriteInputTokenCount", 0) != cached.get("cache_write_tokens", 0)
        or logged_input.get("inputTokenCount", -1) + cached.get("cached_tokens", 0) + cached.get("cache_write_tokens", 0) != usage["input_tokens"]
    ):
        raise ValueError("AWS log counters differ from the response usage")
    completed = response.get("completed_at")
    if type(completed) is not int or completed < datetime.fromisoformat(operation["claimed_at"].replace("Z", "+00:00")).timestamp():
        raise ValueError("Logged completion time is unavailable")
    proof = {
        "contract": CONTRACT,
        "account": account,
        "region": region,
        "provider_request_id": event["requestId"],
        "model_id": model,
        "forwarded_model_id": expected_model,
        "served_service_tier_raw": response.get("service_tier"),
        "request_digest": operation["request_digest"],
        "max_output_tokens": native_request["max_output_tokens"],
        "completed_at": datetime.fromtimestamp(completed, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "provider_log_sha256": payload_digest(event),
        "discarded_response_sha256": payload_digest(response),
        "response": result,
    }
    return proof


def _native(context, audit_key):
    task, grant, operations, validation = context
    # Store digests instead of duplicating large model/tool outputs in an audit.
    return {
        "task": payload_digest(task),
        "grant": payload_digest(grant),
        "operations": {row["arrived_at"]: payload_digest(row) for row in operations if row["arrived_at"] != audit_key},
        "validation": {row["arrived_at"]: payload_digest(row) for row in validation},
    }


def _stopped(context, turn_id, audit_key):
    task, grant, operations, validation = context
    if (
        task.get("state") != "failed"
        or task.get("recovery_required") is not False
        or task.get("queue_ack_status") != "confirmed"
        or (task.get("child_exit") or {}).get("confirmed") is not True
        or not task.get("terminal_event_id")
        or not task.get("finalize_digest")
        or grant.get("execution_capacity_released") is not True
        or (task.get("budget_reservation") or {}).get("targets") != []
        or any(grant.get(key) != task.get(key) for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id"))
    ):
        raise ValueError("Exact stopped Task and released execution capacity are required")
    if "artifact_retention" in task and validate_retention_marker(task)["status"] != "complete":
        raise ValueError("Terminal artifacts are not retained")
    preparations = stopped_source_preparations(task, grant, operations)
    matches = [row for row in operations if row["arrived_at"] == "MODEL#" + turn_id]
    if len(matches) != 1:
        raise ValueError("Exact original model operation is unavailable")
    operation = matches[0]
    for row in operations:
        key = row["arrived_at"]
        if key == audit_key or row in preparations or key.startswith("SOURCE#"):
            continue
        if not key.startswith(("MODEL#", "TOOL#")):
            raise ValueError("Publication or unsupported operation inventory is present")
        if any(row.get(field) != task.get(field) for field in ("task_id", "invocation_id", "generation", "runtime_attempt_id", "scope")):
            raise ValueError("Operation scope differs")
        if row == operation:
            continue
        if row.get("operation_status") != "confirmed" or (key.startswith("TOOL#") and row.get("turn_id") == turn_id):
            raise ValueError("Another unresolved operation or a tool from the unknown turn is present")
        if key.startswith("MODEL#") and (row.get("reservation_status") != "settled" or row.get("usage_logged") is not True):
            raise ValueError("Another model accounting operation is unresolved")
    if not validation:
        from src.agentauth.task_model_binding import TASK_REQUEST_SHAPE

        # Text-only Tasks and the two intrinsic L5 setup capabilities have no
        # detached validation executor or native close marker. Recognize only
        # those frozen authorities; never infer safety for arbitrary tools.
        # The apply transaction also guards absence of the validation marker.
        tools = task.get("tool_grants")
        setup_only = (
            task.get("persona") == "agent-task-l5-setup"
            and grant.get("persona") == task["persona"]
            and isinstance(tools, list)
            and bool(tools)
            and all(isinstance(tool, str) and tool in {"l5_setup.inspect", "l5_setup.execute"} for tool in tools)
        )
        if (
            not (tools == [] or setup_only)
            or grant.get("tool_grants") != tools
            or grant["model_binding"].get("transport") != "anthropic_messages"
            or grant["model_binding"].get("request_shape_version") != TASK_REQUEST_SHAPE
            or any(not row["arrived_at"].startswith("MODEL#") and row["arrived_at"] != audit_key for row in operations)
        ):
            raise ValueError("Absent validation inventory requires a frozen text-only or L5 setup Task without validation authority")
        return operation
    meta = [row for row in validation if row["arrived_at"] == "META"]
    if (
        len(meta) != 1
        or meta[0].get("validation_closed_attempt") != task["runtime_attempt_id"]
        or meta[0].get("validation_active_operation")
        or any(meta[0].get(field) != task[field] for field in ("scope", "generation", "runtime_attempt_id"))
    ):
        raise ValueError("Native validation is not conclusively closed")
    jobs = [row for row in validation if row is not meta[0]]
    identity = {key: task[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")} | task["scope"]
    if len(jobs) != meta[0].get("validation_operation_count", 0) or any(
        not row["arrived_at"].startswith("VALIDATION#")
        or row.get("identity") != identity
        or row.get("phase") not in {"completed", "cancelled"}
        or row.get("request_digest") != payload_digest({"identity": identity, "request": row.get("request")})
        for row in jobs
    ):
        raise ValueError("Native validation inventory is not conclusively closed")
    return operation


def _confirmed(operation, proof, decision):
    from src.agentauth.task_logged_messages_recovery import CONTRACT as MESSAGES_CONTRACT
    from src.agentauth.task_logged_messages_recovery import confirmed_messages

    if proof.get("contract") == MESSAGES_CONTRACT:
        return confirmed_messages(operation, proof, decision)
    result = proof["response"]
    if (
        proof.get("contract") != CONTRACT
        or proof.get("request_digest") != operation["request_digest"]
        or proof.get("model_id") != operation["model_id"]
    ):
        raise ValueError("Trusted logged response is not bound to this operation")
    if token_limit_result(result, requested_max=proof["max_output_tokens"]) != result or result["output"] != []:
        raise ValueError("Only quarantined incomplete output may be reconciled")
    amount = verify_pricing_decision(decision, request_id=operation["turn_id"], org_id=operation["scope"]["tenant"])
    routing = decision["routing"]
    if (
        decision["confidence"] != "verified"
        or amount <= 0
        or normalize_usage(result["usage"], api_format="openai").to_dict() != decision["usage"]
        or routing.get("original_model_id") != operation["model_id"]
        or routing.get("billing_model_id") != operation["model_id"]
        or routing.get("forwarded_model_id") != proof["forwarded_model_id"]
        or routing.get("endpoint_region") != proof["region"]
        or routing.get("served_service_tier_raw") != proof["served_service_tier_raw"]
    ):
        raise ValueError("Verified price does not match original logged usage and routing")
    return {
        **{key: value for key, value in operation.items() if key != "error_code"},
        "operation_status": "confirmed",
        "handoff": "confirmed",
        "reservation_status": "reserved",
        "completed_at": proof["completed_at"],
        "provider_request_id": proof["provider_request_id"],
        "content": [],
        "responses_response": result,
        "stop_reason": "max_output_tokens",
        "usage": {**result["usage"], "estimated_usd": float(amount)},
        "pricing_decision": decision,
        "discarded_response_sha256": proof["discarded_response_sha256"],
    }, amount


def _recovery_checks(repository, context, validation_table, *, exclude=()):
    checks = _checks(repository, context, validation_table, exclude=exclude)
    if not context[3]:
        checks.append(
            {
                "ConditionCheck": {
                    "TableName": validation_table,
                    "Key": _serialize({"event_id": task_partition(context[0]["task_id"]), "arrived_at": "META"}),
                    "ConditionExpression": "attribute_not_exists(event_id)",
                }
            }
        )
    return checks


def _finish_commands(repository, context, validation_table, operation, confirmed, audit):
    task = context[0]
    changed = {**confirmed, "reservation_status": "settled", "usage_logged": True, "logged_response_recovery": audit["snapshot"]}
    replacements = [(operation, changed), (task, {**task, "version": task["version"] + 1}), (audit, {**audit, "phase": "complete"})]
    commands = [
        {"Put": {"TableName": repository.table_name, "Item": _serialize(new), **_condition(old, key_fields=("event_id", "arrived_at"))}}
        for old, new in replacements
    ]
    commands.extend(
        _recovery_checks(repository, context, validation_table, exclude=tuple((repository.table_name, row["arrived_at"]) for row, _ in replacements))
    )
    return _bounded_transaction(commands), changed


async def reconcile_logged_response(
    repository, *, task_id, turn_id, validation_table, budget, writer, evidence, price, reason, apply=False, expected_snapshot=None
):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or (apply and not expected_snapshot):
        raise ValueError("A reason and exact reviewed snapshot are required")
    context = _read(repository, task_id, validation_table)
    task, grant, operations, _ = context
    key = "LOGGED_RESPONSE_RECOVERY#" + turn_id
    operation = _stopped(context, turn_id, key)
    audits = [row for row in operations if row["arrived_at"] == key]
    audit = audits[0] if len(audits) == 1 else None
    if audit:
        plan = audit["plan"]
        if audit.get("scope") != task["scope"] or audit.get("snapshot") != payload_digest(plan):
            raise ValueError("Retained recovery audit differs")
        original = plan["operation"]
    else:
        original = operation
    _unreconciled(original)
    proof = await evidence.read(original, grant)
    if audit:
        if proof != plan["proof"]:
            raise ValueError("Original AWS evidence changed")
        decision = plan["decision"]
    else:
        decision = await price(proof)
    confirmed, amount = _confirmed(original, proof, decision)
    if amount > Decimal(str(grant["limits"]["max_usd"])):
        raise ValueError("Measured cost exceeds original Task allowance")
    if audit and audit.get("phase") == "complete":
        expected = {**confirmed, "reservation_status": "settled", "usage_logged": True, "logged_response_recovery": audit["snapshot"]}
        if operation != expected:
            raise ValueError("Completed reconciliation differs from the native response")
        prior_context = (
            {**task, "version": task["version"] - 1},
            grant,
            [original if row == operation else row for row in operations],
            context[3],
        )
        if _native(prior_context, key) != plan["native"] or (apply and expected_snapshot != audit["snapshot"]):
            raise ValueError("Completed reconciliation inventory differs from its audit")
        await writer.verify(plan["usage_plan"])
        await _verify_meters(budget, operation, plan)
        return {"status": "complete", "snapshot": audit["snapshot"], "actual_usd": str(amount), "task_resumed": False}
    if operation != original or (audit and audit.get("phase") != "reconciling"):
        raise ValueError("Original operation changed before reconciliation")
    if not audit:
        targets = await _targets(budget, task, grant, original)
        for row in targets:
            if row["target"]["entity_type"] == "run" and amount > Decimal(row["fields"][0].split(":")[0]):
                raise ValueError("Measured cost exceeds original model reservation")
        plan = {
            "native": _native(context, key),
            "operation": original,
            "proof": proof,
            "decision": decision,
            "targets": targets,
            "usage_plan": await writer.preview(task, grant, confirmed, decision, targets),
            "reason": reason,
        }
    if plan["native"] != _native(context, key):
        raise ValueError("Stopped Task inventory changed")
    snapshot = payload_digest(plan)
    audit_item = audit or base_item(partition=task_ops_partition(task_id), sort_key=key, record_type="TASK_OPS", scope=task["scope"]) | {
        "phase": "reconciling",
        "snapshot": snapshot,
        "plan": plan,
    }
    start = (
        _bounded_transaction(
            [
                {
                    "Put": {
                        "TableName": repository.table_name,
                        "Item": _serialize(audit_item),
                        "ConditionExpression": "attribute_not_exists(event_id)",
                    }
                },
                *_recovery_checks(repository, context, validation_table),
            ]
        )
        if not audit
        else None
    )
    # Check final writes and conditions before audit, SQL, S3 or Redis effects.
    _finish_commands(repository, context, validation_table, operation, confirmed, audit_item)
    if not apply:
        return {"status": "review", "snapshot": snapshot, "actual_usd": str(amount), "plan": plan, "task_resumed": False}
    if snapshot != expected_snapshot or _native(_read(repository, task_id, validation_table), key) != plan["native"]:
        raise ValueError("Recovery snapshot changed; review a fresh preview")
    if start:
        repository._client.transact_write_items(TransactItems=start)
    await writer.write(plan["usage_plan"])
    await writer.verify(plan["usage_plan"])
    if _native(_read(repository, task_id, validation_table), key) != plan["native"]:
        raise ValueError("Native inventory changed after usage persistence")
    client = await budget.reservations._get_client()
    for row in plan["targets"]:
        target = _restore_target(row["target"])
        if not await client.eval(
            _SETTLE_POSITIVE,
            1,
            target.key(),
            turn_id,
            target.entity_type,
            str(amount),
            budget.reservations._clock(),
            *[value if value is not None else "" for value in row["fields"]],
        ):
            raise ValueError("Original request meter changed; audit retained")
    await _verify_meters(budget, original, plan)
    latest = _read(repository, task_id, validation_table)
    if _native(latest, key) != plan["native"]:
        raise ValueError("Native inventory changed after positive settlement")
    commands, changed = _finish_commands(repository, latest, validation_table, operation, confirmed, audit_item)
    repository._client.transact_write_items(TransactItems=commands)
    if repository._get(changed["event_id"], changed["arrived_at"]) != changed:
        raise ValueError("Native logged response readback differs")
    return {"status": "complete", "snapshot": snapshot, "actual_usd": str(amount), "task_resumed": False}
