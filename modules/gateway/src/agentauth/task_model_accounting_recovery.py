"""Audited positive accounting for a stopped, durably confirmed model response.

No provider call, budget-policy edit or new allocation is permitted. The original
receipt stays untouched until independently verified usage publication and all
original request meters settle. Interrupted progress resumes the same audit.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

from pricing_policy.policy import normalize_usage
from src.agentauth.task_board_read_recovery import _basis, _condition, _model_basis, _read
from src.agentauth.task_budget import _restore_target
from src.agentauth.task_model_pre_send_recovery import _FIELDS, _project_anchor, _targets, _text
from src.tasks.records import base_item, payload_digest, task_ops_partition
from src.tasks.store import _serialize, _serialize_authority

# This is a separate positive settlement, not the historical no-send repair.
# Every original request field is compared before any reduction. A tracker may
# already have completed the exact positive debit; recognize only its complete
# settled shape or exact receipt, never an arbitrary smaller reservation.
_SETTLE_POSITIVE = """
local key, id, kind, actual, now = KEYS[1], ARGV[1], ARGV[2], ARGV[3], tonumber(ARGV[4])
local amount = tonumber(actual)
if not amount or amount <= 0 or amount ~= amount or amount == math.huge then return 0 end
local proof = key .. ':settled:' .. id
local prior = redis.call('GET', proof)
if prior and tonumber(prior) ~= amount then return 0 end
local prefixes = {'', 'pending:', 'bounded:', 'unbounded:', 'retained:'}
local exact, clean = true, true
for i, prefix in ipairs(prefixes) do
    local current = redis.call('HGET', key, prefix .. id) or ''
    if current ~= ARGV[4+i] then exact = false end
    if i > 1 and current ~= '' then clean = false end
end
local current = redis.call('HGET', key, id)
local current_amount, deadline = string.match(current or '', '^([^:]+):([^:]+)$')
local settled = clean and current_amount and tonumber(current_amount) == amount
if kind == 'run' or kind == 'project' then
    local anchor = redis.call('HGET', key, '__initialized__')
    local a, d = string.match(anchor or '', '^([^:]+):([^:]+)$')
    if tonumber(a) ~= 0 or not tonumber(d) or tonumber(d) <= 0 or tonumber(d) == math.huge then return 0 end
end
local _, original_deadline = string.match(ARGV[5], '^([^:]+):([^:]+)$')
if kind == 'run' and (not deadline or deadline ~= original_deadline) then return 0 end
if prior then
    if not clean then return 0 end
    if kind == 'run' then return settled and tonumber(deadline) > now and 1 or 0 end
    return not current and 1 or 0
end
if not exact and not settled then
    if kind == 'run' or kind == 'project' or not clean or current then return 0 end
end
if kind == 'project' then
    if not exact or redis.call('HEXISTS', key, 'retained:' .. id) == 0 then return 0 end
    local aggregate = redis.call('HGET', key, '__settled__')
    local total, original_expiry = string.match(aggregate or '', '^([^:]+):([^:]+)$')
    local expiry = tonumber(original_expiry)
    total = tonumber(total)
    if not total or total < 0 or total ~= total or total == math.huge
        or not expiry or expiry <= 0 or expiry ~= expiry or expiry == math.huge then return 0 end
    redis.call('HSET', key, '__settled__', tostring(total + amount) .. ':' .. original_expiry)
end
if kind == 'run' then
    if not tonumber(deadline) or tonumber(deadline) <= now then return 0 end
    redis.call('HSET', key, id, actual .. ':' .. deadline)
else redis.call('HDEL', key, id) end
for i = 2, #prefixes do redis.call('HDEL', key, prefixes[i] .. id) end
if kind == 'project' then redis.call('SET', proof, actual); redis.call('PERSIST', key)
else redis.call('SET', proof, actual, 'EX', 7776000) end
return 1
"""


def _without_audit(operations, key):
    return [row for row in operations if row["arrived_at"] != key]


def _snapshot(context, audit_key):
    task, grant, operations, validation = context
    return {"task": task, "grant": grant, "operations": _without_audit(operations, audit_key), "validation": validation}


async def _verify_meters(budget, operation, plan):
    client = await budget.reservations._get_client()
    amount = Decimal(plan["decision"]["ledger_cost_usd"])
    for row in plan["targets"]:
        target = _restore_target(row["target"])
        proof = _text(await client.get(target.key() + ":settled:" + operation["turn_id"]))
        if proof is None or Decimal(proof) != amount:
            raise ValueError("Exact positive request settlement is unconfirmed")
        fields = await client.hmget(target.key(), [prefix + operation["turn_id"] for prefix in _FIELDS])
        if any(field is not None for field in fields[1:]):
            raise ValueError("Original request markers remain unresolved")
        if target.entity_type == "run":
            await budget.verify_settlement(operation["turn_id"], amount, [target])
        elif fields[0] is not None:
            raise ValueError("Original hierarchy request reservation remains unresolved")
        if target.entity_type == "project":
            await _project_anchor(client, target.key())


def _checks(repository, context, validation_table, *, exclude=()):
    task, grant, operations, validation = context
    checks = []
    for table, row, keys, serializer in [
        (repository.table_name, task, ("event_id", "arrived_at"), _serialize),
        (repository.authority_table_name, grant, ("pk", "sk"), _serialize_authority),
        *[(repository.table_name, row, ("event_id", "arrived_at"), _serialize) for row in operations],
        *[(validation_table, row, ("event_id", "arrived_at"), _serialize) for row in validation],
    ]:
        if (table, row.get("arrived_at")) in exclude:
            continue
        checks.append(
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": serializer({key: row[key] for key in keys}),
                    **_condition(row, key_fields=keys, serializer=serializer),
                }
            }
        )
    return checks


def _bounded_transaction(commands):
    # Serialized JSON is a conservative upper bound for these string/map/list
    # Dynamo records. Refuse before SQL/Redis effects if the audit cannot fit.
    if len(commands) > 100 or len(json.dumps(commands).encode()) > 3_500_000:
        raise ValueError("Accounting transaction exceeds the bounded native inventory")
    for command in commands:
        value = next(iter(command.values()))
        if "Item" in value and len(json.dumps(value["Item"]).encode()) > 350_000:
            raise ValueError("Accounting audit exceeds the bounded native row")
        if len(value.get("ConditionExpression", "").encode()) > 4000:
            raise ValueError("Accounting condition exceeds the bounded native row")
    return commands


async def reconcile_model_accounting(
    repository, *, task_id, turn_id, validation_table, budget, writer, reason, apply=False, expected_snapshot=None, resolve_decision=None
):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or (apply and not expected_snapshot):
        raise ValueError("A reason and exact reviewed apply snapshot are required")
    context = _read(repository, task_id, validation_table)
    task, grant, operations, validation = context
    basis = _basis(*context)
    matches = [row for row in operations if row["arrived_at"] == "MODEL#" + turn_id]
    if len(matches) != 1:
        raise ValueError("Exact original confirmed model operation is unavailable")
    operation = matches[0]
    key = "MODEL_ACCOUNTING_RECOVERY#" + turn_id
    if any(row["arrived_at"].startswith("MODEL_ACCOUNTING_RECOVERY#") and row["arrived_at"] != key for row in operations):
        raise ValueError("A different accounting audit is already present")
    audits = [row for row in operations if row["arrived_at"] == key]
    audit = audits[0] if len(audits) == 1 else None
    if audit and audit.get("scope") != task["scope"]:
        raise ValueError("Accounting audit scope differs from the original Task")
    if audit and audit.get("phase") == "complete":
        plan = audit["plan"]
        if (
            payload_digest(plan) != audit.get("snapshot")
            or operation.get("accounting_recovery") != audit["snapshot"]
            or operation.get("pricing_decision") != plan["decision"]
            or operation.get("usage_logged") is not True
            or operation.get("reservation_status") != "settled"
            or _model_basis(operation) != _model_basis(plan["operation"])
            or basis != plan["basis"]
        ):
            raise ValueError("Completed accounting audit differs from native evidence")
        await writer.verify(plan["usage_plan"])
        await _verify_meters(budget, operation, plan)
        return {"status": "complete", "snapshot": audit["snapshot"], "actual_usd": plan["decision"]["ledger_cost_usd"], "task_resumed": False}
    if (
        operation.get("reservation_status") != "reserved"
        or operation.get("usage_logged") not in (None, False)
        or operation.get("accounting_recovery") is not None
        or (task.get("budget_reservation") or {}).get("targets") != []
    ):
        raise ValueError("Only the isolated unlogged confirmed response with original reservation is supported")
    if resolve_decision is None:
        from pricing_policy.service_tier_contracts import resolve_historical_service_tier

        resolve_decision = resolve_historical_service_tier
    decision = resolve_decision(operation["pricing_decision"], request_id=turn_id, org_id=task["scope"]["tenant"])
    amount = Decimal(decision["ledger_cost_usd"])
    if (
        decision.get("confidence") != "verified"
        or not amount.is_finite()
        or amount <= 0
        or amount != Decimal(operation["pricing_decision"]["ledger_cost_usd"])
        or amount > Decimal(str(grant["limits"]["max_usd"]))
    ):
        raise ValueError("Exact source-backed positive provider cost is required")
    priced_usage = decision["usage"]
    measured = normalize_usage(
        operation["usage"], api_format="openai", cache_write_ttl=(priced_usage.get("raw") or {}).get("confirmed_cache_write_ttl")
    ).to_dict(include_write_durations="cache_creation_5m_input_tokens" in priced_usage)
    if measured != priced_usage or measured.get("valid") is not True:
        raise ValueError("Priced usage differs from the original measured provider counters")
    if audit:
        plan = audit["plan"]
        if (
            audit.get("phase") != "reconciling"
            or audit.get("snapshot") != payload_digest(plan)
            or plan["decision"] != decision
            or plan["native"] != _snapshot(context, key)
            or plan["basis"] != basis
        ):
            raise ValueError("Retained accounting recovery evidence changed")
    else:
        targets = await _targets(budget, task, grant, operation)  # Read-only original meter discovery; never zero settlement.
        usage_plan = await writer.preview(task, grant, operation, decision, targets)
        plan = {
            "basis": basis,
            "native": _snapshot(context, key),
            "operation": operation,
            "decision": decision,
            "targets": targets,
            "usage_plan": usage_plan,
            "reason": reason,
        }
    snapshot = payload_digest(plan)
    if not audit:
        audit_item = base_item(partition=task_ops_partition(task_id), sort_key=key, record_type="TASK_OPS", scope=task["scope"]) | {
            "phase": "reconciling",
            "snapshot": snapshot,
            "plan": plan,
            "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        start_commands = _bounded_transaction(
            [
                {
                    "Put": {
                        "TableName": repository.table_name,
                        "Item": _serialize(audit_item),
                        "ConditionExpression": "attribute_not_exists(event_id)",
                    }
                },
                *_checks(repository, context, validation_table),
            ]
        )
    if not apply:
        return {"status": "review", "snapshot": snapshot, "actual_usd": str(amount), "plan": plan, "task_resumed": False}
    if snapshot != expected_snapshot:
        raise ValueError("Accounting snapshot changed; review a fresh preview")
    if _snapshot(_read(repository, task_id, validation_table), key) != plan["native"]:
        raise ValueError("Native accounting inventory changed before apply")

    if not audit:
        audit = audit_item
        repository._client.transact_write_items(TransactItems=start_commands)
    await writer.write(plan["usage_plan"])
    await writer.verify(plan["usage_plan"])
    if _snapshot(_read(repository, task_id, validation_table), key) != plan["native"]:
        raise ValueError("Native evidence changed after usage persistence; original model receipt retained")
    client = await budget.reservations._get_client()
    for row in plan["targets"]:
        target = _restore_target(row["target"])
        ok = await client.eval(
            _SETTLE_POSITIVE,
            1,
            target.key(),
            turn_id,
            target.entity_type,
            str(amount),
            budget.reservations._clock(),
            *[value if value is not None else "" for value in row["fields"]],
        )
        if not ok:
            raise ValueError("Original request meter changed; accounting audit retained")
    await _verify_meters(budget, operation, plan)
    latest = _read(repository, task_id, validation_table)
    if _snapshot(latest, key) != plan["native"]:
        raise ValueError("Native evidence changed after positive settlement; original model receipt retained")
    changed = {
        **operation,
        "pricing_decision": decision,
        "usage_logged": True,
        "reservation_status": "settled",
        "accounting_recovery": snapshot,
        "usage": {**operation["usage"], "estimated_usd": float(amount)},
    }
    meta = {
        "TableName": repository.table_name,
        "Key": _serialize({"event_id": task["event_id"], "arrived_at": "META"}),
        **_condition(task, key_fields=("event_id", "arrived_at")),
        "UpdateExpression": "SET #next_version = :next_version",
    }
    meta["ExpressionAttributeNames"]["#next_version"] = "version"
    meta["ExpressionAttributeValues"].update(_serialize({":next_version": task["version"] + 1}))
    repository._client.transact_write_items(
        TransactItems=_bounded_transaction(
            [
                {
                    "Put": {
                        "TableName": repository.table_name,
                        "Item": _serialize(changed),
                        **_condition(operation, key_fields=("event_id", "arrived_at")),
                    }
                },
                {"Update": meta},
                {
                    "Put": {
                        "TableName": repository.table_name,
                        "Item": _serialize({**audit, "phase": "complete"}),
                        **_condition(audit, key_fields=("event_id", "arrived_at")),
                    }
                },
                *_checks(
                    repository,
                    latest,
                    validation_table,
                    exclude=tuple((repository.table_name, name) for name in ("META", operation["arrived_at"], key)),
                ),
            ]
        )
    )
    if repository._get(operation["event_id"], operation["arrived_at"]) != changed:
        raise ValueError("Final confirmed accounting receipt could not be verified")
    await writer.verify(plan["usage_plan"])
    await _verify_meters(budget, operation, plan)
    return {"status": "complete", "snapshot": snapshot, "actual_usd": str(amount), "task_resumed": False}
