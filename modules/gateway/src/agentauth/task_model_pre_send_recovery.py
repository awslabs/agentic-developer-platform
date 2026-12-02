"""Audited maintenance settlement for one proven historical v4 pre-send failure.

This does not resume a Task, create a successor, adjust a budget configuration,
or infer zero from missing usage. The operation stays unknown until every exact
original request meter has a verified zero receipt. Partial progress is durable
and idempotent; the original unknown record is retained in the immutable audit.
"""

import asyncio
import re
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal

from src.agentauth.task_budget import _restore_target
from src.agentauth.task_model_pre_send_evidence import DEFECT, validate_binding
from src.agentauth.task_recovery_eligibility import _inventory
from src.budget.reservations import ReservationTarget
from src.tasks.records import base_item, model_operation_sort_key, payload_digest, task_ops_partition, task_partition
from src.tasks.store import _serialize, _serialize_authority
from src.tasks.task_commands import model_handoff_items

_FIELDS = ("", "pending:", "bounded:", "unbounded:", "retained:")
_INVENTORY_SCAN_COUNT = 1000
_INVENTORY_MAX_PAGES = 10000
_INVENTORY_SECONDS = 60
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def _text(value):
    return value.decode() if isinstance(value, bytes) else value


def _context(repository, task_id, turn_id, validation_table):
    task = repository.read_task(task_id)
    if (
        not task
        or task.get("state") != "failed"
        or task.get("recovery_required") is not False
        or task.get("queue_ack_status") != "confirmed"
        or not (task.get("child_exit") or {}).get("confirmed")
        or not task.get("terminal_event_id")
        or not task.get("finalize_digest")
    ):
        raise ValueError("Exact failed Task termination is not confirmed")
    grant = repository._get_authority("TENANT#" + task["scope"]["tenant"], f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}")
    if (
        not grant
        or grant.get("execution_capacity_released") is not True
        or any(grant.get(k) != task.get(k) for k in ("task_id", "invocation_id", "generation", "runtime_attempt_id"))
    ):
        raise ValueError("Exact stopped Task grant is unavailable")
    rows = _inventory(repository, table=repository.table_name, partition=task_ops_partition(task_id))
    operations = [r for r in rows if r["arrived_at"].startswith(("MODEL#", "TOOL#", "PUBLICATION#"))]
    if len(operations) != 1 or operations[0]["arrived_at"] != model_operation_sort_key(turn_id):
        raise ValueError("Recovery is limited to an isolated first model operation")
    operation = operations[0]
    if operation.get("scope") != task["scope"] or any(
        operation.get(k) != task.get(k) for k in ("task_id", "invocation_id", "generation", "runtime_attempt_id")
    ):
        raise ValueError("Operation does not belong to the stopped Task")
    validate_binding(operation, grant)
    reservation = task.get("budget_reservation")
    if not reservation or reservation.get("targets") != []:
        raise ValueError("This historical repair requires the modern empty admission-target record")
    validation = _inventory(repository, table=validation_table, partition=task_partition(task_id))
    # This repair only reconciles model accounting; it cannot approve successor
    # eligibility. Require the exact stopped runtime's empty closure inventory.
    if (
        len(validation) != 1
        or validation[0]["arrived_at"] != "META"
        or validation[0].get("runtime_attempt_id") != task["runtime_attempt_id"]
        or validation[0].get("scope") != task["scope"]
        or validation[0].get("generation") != task["generation"]
        or validation[0].get("validation_closed_attempt") != task["runtime_attempt_id"]
        or validation[0].get("validation_active_operation")
        or validation[0].get("validation_operation_count", 0) != 0
        or any(name in validation[0] and validation[0][name] != task[name] for name in ("scope", "task_id", "invocation_id", "generation"))
    ):
        raise ValueError("Exact empty native validation closure is not confirmed")
    return task, grant, operation, validation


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
        raise ValueError("Only this unresolved historical pre-send operation can be reconciled")


async def _reservation_keys(client, tenant, run_key):
    """Complete a bounded global SCAN before using any matching reservation.

    Redis COUNT describes database work, not MATCH results. Settlement receipts
    and other tenants can occupy most pages, so the matching-hash cap cannot be
    used as a database pagination bound. The deadline bounds global traversal;
    neither it nor the separate page/key bounds allow a partial inventory.
    """
    if any(c in tenant for c in "{}*?[]"):
        raise ValueError("Unsupported reservation tenant namespace")
    keys, cursor = {run_key}, 0
    try:
        async with asyncio.timeout(_INVENTORY_SECONDS):
            for _ in range(_INVENTORY_MAX_PAGES):
                cursor, page = await client.scan(cursor, match="budget:resv:{" + tenant + "}:*", count=_INVENTORY_SCAN_COUNT)
                keys.update(_text(k) for k in page if ":settled:" not in _text(k))
                if len(keys) > 5000:
                    raise ValueError("Reservation inventory exceeds bound")
                if not int(cursor):
                    return keys
    except TimeoutError:
        raise ValueError("Reservation inventory deadline incomplete") from None
    raise ValueError("Reservation inventory pagination incomplete")


def _known_flow_receipt(key, tenant):
    """Recognize only receipts written by budget_writeoff and meter_recovery.

    Both writers append a UUID to the flow model meter's exact namespace. These
    are string proofs, not request meters; a suffix match alone is insufficient.
    Keep this reader independent of the orchestration application's imports.
    """
    namespace = "budget:resv:{" + tenant + "}:flow:flow:"
    return (
        key.startswith(namespace)
        and re.fullmatch(rf"{_UUID}:models:run:lifetime:(?:writeoff|recovery-resolution):{_UUID}", key[len(namespace) :]) is not None
    )


def _project_estimate_receipt(key, tenant):
    """Identify the durable marker from legacy project-owner-estimates/v1.

    That operator writer appended the reviewed SHA256 to a Project meter and
    stored the same digest as a persistent string. It is not a request meter or
    measured settlement. Recognizing it grants no authority over its estimates.
    """
    namespace = "budget:resv:{" + tenant + "}:project:"
    match = re.fullmatch(rf"{_UUID}:run:1970-01-01:owner-estimate:([0-9a-f]{{64}})", key[len(namespace) :]) if key.startswith(namespace) else None
    return match.group(1) if match else None


async def _targets(budget, task, grant, operation):
    """Discover actual persisted request fields, never manufacture Project keys."""
    client = await budget.reservations._get_client()
    tenant, turn = task["scope"]["tenant"], operation["turn_id"]
    run = replace(budget._target(scope="task:" + task["task_id"], cap=grant["limits"]["max_usd"]), entity_type="run")
    keys = await _reservation_keys(client, tenant, run.key())
    found = []
    for key in sorted(keys):
        kind = _text(await client.type(key))
        if _known_flow_receipt(key, tenant):
            if kind != "string":
                raise ValueError("Known flow accounting receipt is not a string")
            continue
        if (digest := _project_estimate_receipt(key, tenant)) is not None:
            if kind != "string" or _text(await client.get(key)) != digest or await client.ttl(key) != -1:
                raise ValueError("Project owner-estimate receipt differs from its durable digest")
            continue
        if kind not in {"hash", "none"}:
            raise ValueError("Unrecognized reservation key type; expected a meter hash")
        fields = [_text(v) for v in await client.hmget(key, [p + turn for p in _FIELDS])]
        if not any(v is not None for v in fields):
            continue
        if key == run.key():
            target = run
        else:
            suffix = key.removeprefix("budget:resv:{" + tenant + "}:")
            pieces = suffix.split(":")
            if len(pieces) != 4:
                raise ValueError("Unrecognized original reservation key")
            kind, entity, period, start = pieces
            if kind == "project":
                scope = grant["input"].get("work_scope") or {}
                if entity != scope.get("project_id") or period != "run" or start != "1970-01-01":
                    raise ValueError("Persisted Project reservation differs from original grant")
                target = ReservationTarget(
                    tenant,
                    kind,
                    entity,
                    period,
                    start,
                    Decimal(0),
                    ttl_seconds=1000000000000,
                    require_initialization=True,
                    retain_until_settlement=True,
                )
            elif kind in {"user", "team", "department", "org"} and period in {"daily", "weekly", "monthly"}:
                target = ReservationTarget(tenant, kind, entity, period, start, Decimal(0))
            else:
                raise ValueError("Unsupported original reservation kind")
        if target.key() != key or (target.require_initialization and not await client.hexists(key, "__initialized__")):
            raise ValueError("Original strict reservation lacks its anchor")
        if target.entity_type == "project":
            await _project_anchor(client, key)
        if fields[0] is None or (target.entity_type == "project" and fields[4] is None):
            raise ValueError("Original request reservation is incomplete")
        for value in fields:
            if value is not None:
                amount, deadline = value.split(":", 1)
                if not Decimal(amount).is_finite() or Decimal(amount) < 0 or not Decimal(deadline).is_finite():
                    raise ValueError("Invalid original reservation value")
        if await client.get(key + ":settled:" + turn) is not None:
            raise ValueError("Original reservation already has a settlement receipt")
        recorded = asdict(target)
        recorded["headroom_usd"] = str(recorded["headroom_usd"])
        found.append({"target": recorded, "fields": fields})
    if not any(_restore_target(r["target"]).key() == run.key() for r in found):
        raise ValueError("Original per-Task run reservation is missing")
    if grant["input"].get("work_scope") and sum(r["target"]["entity_type"] == "project" for r in found) != 1:
        raise ValueError("Original Project request reservation is missing")
    return found


# Private to this proof-gated maintenance path. Exact field CAS prevents a
# late settlement or another reconciler from overwriting anything observed.
# It never changes the Project aggregate: the independently proved debit is 0.
_SETTLE = """
local key, id, kind = KEYS[1], ARGV[1], ARGV[2]
local proof = key .. ':settled:' .. id
local prior = redis.call('GET', proof)
if prior then return tonumber(prior) == 0 and 1 or 0 end
local prefixes = {'', 'pending:', 'bounded:', 'unbounded:', 'retained:'}
for i, prefix in ipairs(prefixes) do
    local current = redis.call('HGET', key, prefix .. id) or ''
    if current ~= ARGV[3+i] then return 0 end
end
if kind == 'run' or kind == 'project' then
    if redis.call('HEXISTS', key, '__initialized__') == 0 then return 0 end
end
if kind == 'project' then
    local aggregate = redis.call('HGET', key, '__settled__')
    local a, d = string.match(aggregate or '', '^([^:]+):([^:]+)$')
    local amount, deadline = tonumber(a), tonumber(d)
    if not amount or amount ~= amount or amount < 0 or amount == math.huge
        or not deadline or deadline ~= deadline or deadline <= 0 or deadline == math.huge then return 0 end
end
if kind == 'run' then
    local _, deadline = string.match(ARGV[4], '^([^:]+):([^:]+)$')
    if not tonumber(deadline) or tonumber(deadline) <= tonumber(ARGV[3]) then return 0 end
    redis.call('HSET', key, id, '0:' .. deadline)
else
    redis.call('HDEL', key, id)
end
for i = 2, #prefixes do redis.call('HDEL', key, prefixes[i] .. id) end
if kind == 'project' then redis.call('SET', proof, '0')
else redis.call('SET', proof, '0', 'EX', 7776000) end
return 1
"""


async def _project_anchor(client, key):
    aggregate = _text(await client.hget(key, "__settled__"))
    if not aggregate or not await client.hexists(key, "__initialized__"):
        raise ValueError("Original Project aggregate is unavailable")
    amount, deadline = aggregate.split(":")
    value, expiry = Decimal(amount), Decimal(deadline)
    if not value.is_finite() or value < 0 or not expiry.is_finite() or expiry <= 0:
        raise ValueError("Original Project aggregate is invalid")


async def _verify(budget, turn, rows):
    client = await budget.reservations._get_client()
    for row in rows:
        target = _restore_target(row["target"])
        if target.entity_type == "project":
            await _project_anchor(client, target.key())
        if _text(await client.get(target.key() + ":settled:" + turn)) != "0":
            raise ValueError("Original request settlement is unconfirmed")
        fields = await client.hmget(target.key(), [prefix + turn for prefix in _FIELDS])
        if any(v is not None for v in fields[1:]):
            raise ValueError("Original request markers remain unresolved")
        if target.entity_type == "run":
            await budget.verify_settlement(turn, 0, [target])
        elif fields[0] is not None:
            raise ValueError("Original non-Task request entry remains unresolved")


def _operation_condition(operation):
    return {
        "ConditionExpression": "owner_token = :owner AND request_digest = :digest AND operation_status = :unknown "
        "AND handoff = :unknown AND reservation_status = :unknown AND #usage = :null "
        "AND attribute_not_exists(provider_request_id) AND attribute_not_exists(pre_send_recovery) "
        "AND (attribute_not_exists(usage_logged) OR usage_logged = :false)",
        "ExpressionAttributeNames": {"#usage": "usage"},
        "ExpressionAttributeValues": _serialize(
            {":owner": operation["owner_token"], ":digest": operation["request_digest"], ":unknown": "unknown", ":null": None, ":false": False}
        ),
    }


def _task_condition(task):
    return {
        "ConditionExpression": "#version = :version AND #state = :failed AND runtime_attempt_id = :attempt",
        "ExpressionAttributeNames": {"#version": "version", "#state": "state"},
        "ExpressionAttributeValues": _serialize({":version": task["version"], ":failed": "failed", ":attempt": task["runtime_attempt_id"]}),
    }


def _grant_check(repository, task, grant):
    return {
        "ConditionCheck": {
            "TableName": repository.authority_table_name,
            "Key": _serialize(
                {"pk": "TENANT#" + task["scope"]["tenant"], "sk": f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}"}
            ),
            "ConditionExpression": "runtime_attempt_id = :attempt AND execution_capacity_released = :true "
            "AND model_binding = :grant_model_binding AND #input = :grant_input AND limits = :grant_limits AND #harness = :grant_harness",
            "ExpressionAttributeNames": {"#input": "input", "#harness": "harness"},
            "ExpressionAttributeValues": _serialize_authority(
                {
                    ":attempt": task["runtime_attempt_id"],
                    ":true": True,
                    ":grant_model_binding": grant["model_binding"],
                    ":grant_input": grant["input"],
                    ":grant_limits": grant["limits"],
                    ":grant_harness": grant["harness"],
                }
            ),
        }
    }


def _validation_check(table, validation):
    row = validation[0]
    names, values, predicates = {}, {}, []
    fields = set(row) - {"event_id", "arrived_at"}
    fields.update({"scope", "task_id", "invocation_id", "generation", "validation_operation_count", "validation_active_operation"})
    for index, field in enumerate(sorted(fields)):
        name, value = f"#f{index}", f":v{index}"
        names[name] = field
        if field in row:
            values[value] = row[field]
            predicates.append(f"{name} = {value}")
        else:
            predicates.append(f"attribute_not_exists({name})")
    return {
        "ConditionCheck": {
            "TableName": table,
            "Key": _serialize({"event_id": row["event_id"], "arrived_at": "META"}),
            "ConditionExpression": " AND ".join(predicates),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": _serialize(values),
        }
    }


async def reconcile_pre_send(repository, *, budget, evidence, task_id, turn_id, validation_table, reason, apply=False, expected_snapshot=None):
    if not reason.strip() or len(reason) > 1000 or (apply and not expected_snapshot):
        raise ValueError("A reason and an exact reviewed apply snapshot are required")
    task, grant, operation, validation = _context(repository, task_id, turn_id, validation_table)
    key = {"event_id": task_ops_partition(task_id), "arrived_at": "MODEL_RECOVERY#" + turn_id}
    audit = repository._get(key["event_id"], key["arrived_at"])
    if audit and audit.get("phase") == "complete":
        if (
            operation.get("pre_send_recovery") != audit["snapshot"]
            or operation.get("operation_status") != "rejected"
            or operation.get("handoff") != "not_started"
            or operation.get("reservation_status") != "settled"
        ):
            raise ValueError("Completed recovery audit differs from operation")
        await _verify(budget, turn_id, audit["plan"]["targets"])
        return {"status": "complete", "snapshot": audit["snapshot"], "task_resumed": False}
    _unreconciled(operation)
    proof = await evidence.read(operation, grant)
    if proof.get("defect") != DEFECT:
        raise ValueError("Unsupported pre-send defect proof")
    if audit:
        plan = audit["plan"]
        if (
            audit.get("phase") != "reconciling"
            or plan["operation"] != operation
            or plan["proof"] != proof
            or plan["task_version"] != task["version"]
            or plan["grant_sha256"] != payload_digest(grant)
            or plan["validation_sha256"] != payload_digest(validation)
        ):
            raise ValueError("Retained recovery evidence changed")
    else:
        plan = {
            "operation": operation,
            "proof": proof,
            "targets": await _targets(budget, task, grant, operation),
            "task_version": task["version"],
            "grant_sha256": payload_digest(grant),
            "validation_sha256": payload_digest(validation),
            "reason": reason,
        }
    snapshot = payload_digest(plan)
    if not apply:
        return {"status": "review", "snapshot": snapshot, "plan": plan, "task_resumed": False}
    if snapshot != expected_snapshot:
        raise ValueError("Recovery snapshot changed; review a fresh preview")
    if not audit:
        audit = base_item(partition=key["event_id"], sort_key=key["arrived_at"], record_type="TASK_OPS", scope=task["scope"]) | {
            "phase": "reconciling",
            "snapshot": snapshot,
            "plan": plan,
            "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        repository._client.transact_write_items(
            TransactItems=[
                {"Put": {"TableName": repository.table_name, "Item": _serialize(audit), "ConditionExpression": "attribute_not_exists(event_id)"}},
                {
                    "ConditionCheck": {
                        "TableName": repository.table_name,
                        "Key": _serialize({"event_id": operation["event_id"], "arrived_at": operation["arrived_at"]}),
                        **_operation_condition(operation),
                    }
                },
                {
                    "ConditionCheck": {
                        "TableName": repository.table_name,
                        "Key": _serialize({"event_id": task_partition(task_id), "arrived_at": "META"}),
                        **_task_condition(task),
                    }
                },
                _grant_check(repository, task, grant),
                _validation_check(validation_table, validation),
            ]
        )
    if _context(repository, task_id, turn_id, validation_table) != (task, grant, operation, validation):
        raise ValueError("Task evidence changed before settlement; unknown operation retained")
    client = await budget.reservations._get_client()
    for row in plan["targets"]:
        target = _restore_target(row["target"])
        settled = await client.eval(
            _SETTLE,
            1,
            target.key(),
            turn_id,
            target.entity_type,
            budget.reservations._clock(),
            *[value if value is not None else "" for value in row["fields"]],
        )
        if not settled:
            raise ValueError("Original reservation changed; unknown operation retained")
    await _verify(budget, turn_id, plan["targets"])
    # No model receipt becomes consumable before every recorded meter verifies.
    if _context(repository, task_id, turn_id, validation_table) != (task, grant, operation, validation):
        raise ValueError("Task evidence changed after settlement; unknown operation retained")
    changed = {
        **operation,
        "operation_status": "rejected",
        "handoff": "not_started",
        "reservation_status": "settled",
        "error_code": "model_access_denied",
        "pre_send_recovery": snapshot,
    }
    commands = model_handoff_items(repository, operation, changed, task, now=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    meta = {
        "TableName": repository.table_name,
        "Key": _serialize({"event_id": task_partition(task_id), "arrived_at": "META"}),
        **_task_condition(task),
        "UpdateExpression": "SET #version = :next, event_sequence = :sequence",
    }
    meta["ExpressionAttributeValues"].update(_serialize({":next": task["version"] + 1, ":sequence": task["event_sequence"] + len(commands) // 2}))
    repository._client.transact_write_items(
        TransactItems=[
            {"Put": {"TableName": repository.table_name, "Item": _serialize(changed), **_operation_condition(operation)}},
            {"Update": meta},
            {
                "Put": {
                    "TableName": repository.table_name,
                    "Item": _serialize({**audit, "phase": "complete"}),
                    "ConditionExpression": "#phase = :phase AND #snapshot = :snapshot",
                    "ExpressionAttributeNames": {"#phase": "phase", "#snapshot": "snapshot"},
                    "ExpressionAttributeValues": _serialize({":phase": "reconciling", ":snapshot": snapshot}),
                }
            },
            _grant_check(repository, task, grant),
            _validation_check(validation_table, validation),
            *commands,
        ]
    )
    await _verify(budget, turn_id, plan["targets"])
    if repository._get(operation["event_id"], operation["arrived_at"]) != changed:
        raise ValueError("Final operation readback differs")
    return {"status": "complete", "snapshot": snapshot, "task_resumed": False}
