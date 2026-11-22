"""Explicit human estimates for individual lost observations; never provider evidence.

The authorization commits before Redis changes. A scoped Redis proof permits crash
replay; the original gap is resolved only after the estimate is retained. Usage
logs and measured settlement receipts are never synthesized or overwritten.
"""

import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from src.budget.enforcement_settings import BudgetAccountingGap, flow_key
from src.shared.models.budget import BudgetSettlementReceipt
from src.shared.models.usage import UsageLog

from .continuation import digest
from .cost import escape_like
from .flow_budget import get_flow_reservations
from .flow_meter import meter_target
from .models import OrchestrationDecision
from .policy_admission import load_in_force_policy
from .shared_amendment import current_plan
from .shared_budget import accepted_document_hash
from .state import ActorKind

CONTRACT = "owner-budget-writeoff/v1"
AUTHORIZED = "budget_writeoff_authorized"
SETTLED = "budget_writeoff_settled"


class BudgetWriteoffError(ValueError):
    pass


class BudgetWriteoffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_plan_version: int = Field(gt=0)
    expected_plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: UUID
    estimated_usd: Decimal = Field(gt=0, le=100000, decimal_places=6)
    reason: str = Field(min_length=20, max_length=4000)
    expected_snapshot: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def identities(org_id, flow_id, request_id):
    key = f"{CONTRACT}:{org_id}:{flow_id}:{request_id}"
    return str(uuid5(NAMESPACE_URL, key)), str(uuid5(NAMESPACE_URL, key + ":settled"))


def require_human(actor):
    if actor.actor_kind != ActorKind.HUMAN or actor.actor_role != "platform_admin":
        raise BudgetWriteoffError("human_platform_admin_required")


async def prepare_writeoff(db, *, flow_id, actor, request, lock=False):
    require_human(actor)
    flow, plan = await current_plan(db, flow_id=flow_id, actor=actor, lock=lock)
    if (plan.version, plan.plan_hash) != (request.expected_plan_version, request.expected_plan_hash) or plan.plan_hash != accepted_document_hash(
        plan.plan_document
    ):
        raise BudgetWriteoffError("accepted_plan_changed")
    if not flow.execution_paused:
        raise BudgetWriteoffError("pause_flow_before_writeoff")
    inputs = await load_in_force_policy(db, org_id=actor.org_id, flow_id=flow_id)
    if inputs.refusal or inputs.policy is None:
        raise BudgetWriteoffError("accepted_policy_unavailable")
    request_id = str(request.request_id)
    gap = await db.scalar(
        select(BudgetAccountingGap).where(BudgetAccountingGap.request_id == request_id).with_for_update()
        if lock
        else select(BudgetAccountingGap).where(BudgetAccountingGap.request_id == request_id)
    )
    if gap is None or gap.scope_key != flow_key(actor.org_id, flow_id) or gap.resolved_at is not None:
        raise BudgetWriteoffError("exact_unresolved_flow_gap_required")
    receipt = await db.get(BudgetSettlementReceipt, (actor.org_id, request_id))
    if receipt is not None:
        raise BudgetWriteoffError("measured_receipt_requires_normal_reconciliation")
    rows = list(
        await db.scalars(
            select(UsageLog).where(
                UsageLog.org_id == actor.org_id,
                UsageLog.request_id == request_id,
                UsageLog.graph_address.like(escape_like(flow.slug) + "/%", escape="\\"),
            )
        )
    )
    if len(rows) != 1 or rows[0].cost_usd != 0:
        raise BudgetWriteoffError("unpriced_failed_flow_observation_required")
    observation = rows[0]
    upstream_error = (
        500 <= observation.status_code < 600
        and bool(observation.provider_request_id and observation.provider_request_id.strip())
        and observation.pricing_decision is None
    )
    if observation.status_code != 499 and not upstream_error:
        raise BudgetWriteoffError("unpriced_failed_flow_observation_required")
    target = meter_target(org_id=actor.org_id, flow_id=flow_id, policy=inputs.policy)
    store = get_flow_reservations()
    if not store.enabled:
        raise BudgetWriteoffError("meter_unavailable")
    client = await store._get_client()
    meter_keys = [target.key()]
    # Server-recorded attribution, never caller-supplied scopes. Missing expired
    # lifetime counters remain missing; existing observations settle together.
    # Related fields may expire before their containing hash. The live flow
    # observation remains required; a human estimate never renews those fields.
    for kind, identity in (("run", rows[0].agent_run_id), ("chain", rows[0].chain_id)):
        if identity:
            key = f"budget:resv:{{{actor.org_id}}}:{kind}:{identity}:run:lifetime"
            entries = await client.hgetall(key)
            if entries and (request_id in entries or "unbounded:" + request_id in entries):
                meter_keys.append(key)
    project_key = None
    if observation.project_id:
        from src.budget.project_budget import project_target

        # Captured request attribution survives subsequent flow/project moves.
        project_key = project_target(actor.org_id, observation.project_id).key()
        meter_keys.append(project_key)
    meters = {}
    for key in meter_keys:
        entries = await client.hgetall(key)
        fields = [request_id, "unbounded:" + request_id]
        if key in {target.key(), project_key}:
            fields.append("__initialized__")
        if key == project_key:
            fields.append("retained:" + request_id)
        try:
            for field in fields:
                amount, deadline = map(Decimal, entries[field].split(":"))
                if not amount.is_finite() or amount != 0 or not deadline.is_finite() or deadline < 0:
                    raise ValueError()
                if (
                    (key == target.key() and field != "unbounded:" + request_id) or (key == project_key and field == request_id)
                ) and deadline <= Decimal(str(store._clock())):
                    raise ValueError()
            forbidden = ("pending:", "bounded:") if key == project_key else ("pending:", "bounded:", "retained:")
            if any(prefix + request_id in entries for prefix in forbidden):
                raise ValueError()
            if key == project_key and (await client.ttl(key) != -1 or await client.exists(key + ":settled:" + request_id)):
                raise ValueError()
        except (KeyError, ValueError, ArithmeticError):
            raise BudgetWriteoffError("live_unbounded_observation_required") from None
        meters[key] = {field: entries[field] for field in fields}
    document = {
        "contract": CONTRACT,
        "org_id": actor.org_id,
        "flow_id": flow_id,
        "plan_version": plan.version,
        "plan_hash": plan.plan_hash,
        "request_id": request_id,
        "estimated_usd": str(request.estimated_usd),
        "basis": "owner_approved_writeoff_estimate",
        "measured": False,
        "reason": request.reason,
        "actor_id": actor.actor_id,
        "scope_key": target.key(),
        "gap_created_at": gap.created_at.isoformat(),
        "usage_log_id": rows[0].id,
        "observation_status_code": observation.status_code,
        "observation_kind": "upstream_error_without_usage" if upstream_error else "cancelled_without_usage",
        "provider_request_id": observation.provider_request_id,
        "usage_timestamp": rows[0].timestamp.isoformat(),
        "meters_before": meters,
        "agent_run_id": rows[0].agent_run_id,
        "chain_id": rows[0].chain_id,
        "scope": "flow_delivery_and_project" if project_key else "flow_delivery_only",
        **({"project_scope_key": project_key, "project_id": observation.project_id} if project_key else {}),
        "measured_usage_unchanged": True,
    }
    return document, target, gap


async def preview_writeoff(db, *, flow_id, actor, request):
    document, _, _ = await prepare_writeoff(db, flow_id=flow_id, actor=actor, request=request)
    return {**document, "snapshot": digest(document)}


async def retain_writeoff(store, target, document, decision_id):
    """CAS only this observed request; preserve all deadlines and other fields."""
    script = """
    local id, estimate, decision, now, flow_key, project_key = ARGV[1], ARGV[2], ARGV[3], tonumber(ARGV[4]), ARGV[5], ARGV[6]
    local proof = KEYS[#KEYS]
    local prior = redis.call('GET', proof)
    if prior and prior ~= decision then return 0 end
    local deadlines, ttl = {}, 0
    local function parse(value)
        if not value then return nil end
        local a, d = string.match(value, '^([^:]+):([^:]+)$')
        a, d = tonumber(a), tonumber(d)
        if not a or not d or a ~= a or d ~= d or a < 0 or d < 0
            or a == math.huge or d == math.huge then return nil end
        return a, d
    end
    -- Validate every participating counter before writing any of them.
    for i = 1, #KEYS - 1 do
        local key, offset = KEYS[i], 6 + (i - 1) * 4
        local value = redis.call('HGET', key, id)
        local amount, deadline = parse(value)
        local anchor = redis.call('HGET', key, '__initialized__')
        if key == flow_key then
            local aa, ad = parse(anchor)
            if aa ~= 0 or ad <= now or not amount or deadline <= now then return 0 end
        end
        for _, prefix in ipairs({'pending:', 'bounded:'}) do
            if redis.call('HEXISTS', key, prefix .. id) == 1 then return 0 end
        end
        local retained = redis.call('HGET', key, 'retained:' .. id)
        if key == project_key then
            local aa = parse(anchor)
            local ra = parse(retained)
            if aa ~= 0 or ra ~= 0 or not amount or deadline <= now
                or redis.call('TTL', key) ~= -1
                or redis.call('EXISTS', key .. ':settled:' .. id) == 1
                or retained ~= ARGV[offset + 4] then return 0 end
        elseif retained then return 0 end
        local marker = redis.call('HGET', key, 'unbounded:' .. id)
        local _, expected_deadline = parse(ARGV[offset + 2])
        if key ~= flow_key and key ~= project_key and not value and not marker
            and expected_deadline and expected_deadline <= now then
            -- Expired related observations may disappear after authorization
            -- or before crash replay. Never recreate them or their counters.
            deadlines[i] = false
        else
            if not amount then return 0 end
            if prior then
                if amount ~= tonumber(estimate) or marker then return 0 end
            else
                if value ~= ARGV[offset + 2] or marker ~= ARGV[offset + 3]
                    or ((key == flow_key or key == project_key) and anchor ~= ARGV[offset + 1]) then return 0 end
            end
            local retention = redis.call('TTL', key)
            if key ~= project_key and retention <= 0 then return 0 end
            ttl = math.max(ttl, retention)
            deadlines[i] = string.match(value, '^[^:]+:([^:]+)$')
        end
    end
    if prior then return 1 end
    for i = 1, #KEYS - 1 do
        if deadlines[i] then
            redis.call('HSET', KEYS[i], id, estimate .. ':' .. deadlines[i])
            redis.call('HDEL', KEYS[i], 'unbounded:' .. id)
        end
    end
    if project_key ~= '' then redis.call('SET', proof, decision)
    else redis.call('SET', proof, decision, 'EX', ttl) end
    return 1
    """
    keys = sorted(document["meters_before"])
    if target.key() not in keys or any(not key.startswith(f"budget:resv:{{{target.org_id}}}:") for key in keys):
        raise BudgetWriteoffError("writeoff_scope_conflict")
    rid = document["request_id"]
    before = document["meters_before"]
    project_key = document.get("project_scope_key", "")
    if project_key:
        from src.budget.project_budget import project_target

        if project_key != project_target(target.org_id, document.get("project_id")).key() or project_key not in keys:
            raise BudgetWriteoffError("writeoff_project_scope_conflict")
    expected = [
        value
        for key in keys
        for value in (
            before[key].get("__initialized__", ""),
            before[key][rid],
            before[key]["unbounded:" + rid],
            before[key].get("retained:" + rid, ""),
        )
    ]
    return bool(
        await (await store._get_client()).eval(
            script,
            len(keys) + 1,
            *keys,
            target.key() + ":writeoff:" + rid,
            rid,
            document["estimated_usd"],
            decision_id,
            store._clock(),
            target.key(),
            project_key,
            *expected,
        )
    )


async def accept_writeoff(db, *, flow_id, actor, request):
    require_human(actor)
    if request.expected_snapshot is None:
        raise BudgetWriteoffError("preview_snapshot_required")
    flow, plan = await current_plan(db, flow_id=flow_id, actor=actor, lock=True)
    if (plan.version, plan.plan_hash) != (request.expected_plan_version, request.expected_plan_hash) or plan.plan_hash != accepted_document_hash(
        plan.plan_document
    ):
        raise BudgetWriteoffError("accepted_plan_changed")
    auth_id, settled_id = identities(actor.org_id, flow_id, request.request_id)
    authorization = await db.get(OrchestrationDecision, auth_id)
    if authorization is None:
        document, _, _ = await prepare_writeoff(db, flow_id=flow_id, actor=actor, request=request, lock=True)
        if digest(document) != request.expected_snapshot:
            raise BudgetWriteoffError("writeoff_preview_changed")
        authorization = OrchestrationDecision(
            id=auth_id,
            org_id=actor.org_id,
            flow_id=flow_id,
            kind=AUTHORIZED,
            actor_id=actor.actor_id,
            actor_role=actor.actor_role,
            actor_kind="human",
            reason=json.dumps({**document, "snapshot": request.expected_snapshot}),
        )
        db.add(authorization)
        # Durable authority must exist even if Redis succeeds and SQL later fails.
        await db.commit()
    data = json.loads(authorization.reason)
    if (
        authorization.kind != AUTHORIZED
        or authorization.actor_kind != "human"
        or authorization.org_id != actor.org_id
        or authorization.flow_id != flow_id
        or authorization.actor_id != actor.actor_id
        or data["snapshot"] != request.expected_snapshot
        or data["request_id"] != str(request.request_id)
        or Decimal(data["estimated_usd"]) != request.estimated_usd
        or data["reason"] != request.reason
    ):
        raise BudgetWriteoffError("writeoff_authorization_conflict")
    completed = await db.get(OrchestrationDecision, settled_id)
    if completed is not None:
        return {"accepted": True, "created": False, "decision_id": settled_id, **json.loads(completed.reason)}
    flow, plan = await current_plan(db, flow_id=flow_id, actor=actor, lock=True)
    # Another retry may have completed while this request waited for the lock.
    completed = await db.get(OrchestrationDecision, settled_id)
    if completed is not None:
        return {"accepted": True, "created": False, "decision_id": settled_id, **json.loads(completed.reason)}
    if (plan.version, plan.plan_hash) != (request.expected_plan_version, request.expected_plan_hash):
        raise BudgetWriteoffError("accepted_plan_changed")
    if not flow.execution_paused:
        raise BudgetWriteoffError("pause_flow_before_writeoff")
    gap = await db.scalar(select(BudgetAccountingGap).where(BudgetAccountingGap.request_id == str(request.request_id)).with_for_update())
    if gap is None or gap.scope_key != flow_key(actor.org_id, flow_id) or gap.resolved_at is not None:
        raise BudgetWriteoffError("exact_unresolved_flow_gap_required")
    if await db.get(BudgetSettlementReceipt, (actor.org_id, str(request.request_id))) is not None:
        raise BudgetWriteoffError("measured_receipt_requires_normal_reconciliation")
    inputs = await load_in_force_policy(db, org_id=actor.org_id, flow_id=flow_id)
    if inputs.refusal or inputs.policy is None:
        raise BudgetWriteoffError("accepted_policy_unavailable")
    target = meter_target(org_id=actor.org_id, flow_id=flow_id, policy=inputs.policy)
    if target.key() != data["scope_key"] or not await retain_writeoff(get_flow_reservations(), target, data, auth_id):
        raise BudgetWriteoffError("writeoff_meter_changed_authorization_retained")
    gap.resolved_at = datetime.now(UTC)
    result = {**data, "authorization_decision_id": auth_id, "resolved_at": gap.resolved_at.isoformat()}
    db.add(
        OrchestrationDecision(
            id=settled_id,
            org_id=actor.org_id,
            flow_id=flow_id,
            kind=SETTLED,
            actor_id=actor.actor_id,
            actor_role=actor.actor_role,
            actor_kind="human",
            reason=json.dumps(result),
        )
    )
    await db.commit()
    return {"accepted": True, "created": True, "decision_id": settled_id, **result}


async def flow_writeoff_estimates(db, flow, *, run_id=None):
    rows = await db.scalars(
        select(OrchestrationDecision).where(
            OrchestrationDecision.org_id == flow.org_id, OrchestrationDecision.flow_id == flow.id, OrchestrationDecision.kind == SETTLED
        )
    )
    result = {}
    for row in rows:
        data = json.loads(row.reason)
        if data.get("contract") != CONTRACT or data.get("measured") is not False or row.actor_kind != "human":
            raise BudgetWriteoffError("writeoff_receipt_unverifiable")
        auth_id, settled_id = identities(flow.org_id, flow.id, data["request_id"])
        authorization = await db.get(OrchestrationDecision, auth_id)
        amount = Decimal(data["estimated_usd"])
        if (
            row.id != settled_id
            or data.get("org_id") != flow.org_id
            or data.get("flow_id") != flow.id
            or data.get("basis") != "owner_approved_writeoff_estimate"
            or data.get("authorization_decision_id") != auth_id
            or not amount.is_finite()
            or amount <= 0
            or authorization is None
            or authorization.kind != AUTHORIZED
            or authorization.actor_kind != "human"
            or authorization.actor_id != row.actor_id
        ):
            raise BudgetWriteoffError("writeoff_receipt_unverifiable")
        original = json.loads(authorization.reason)
        if any(data.get(key) != value for key, value in original.items()):
            raise BudgetWriteoffError("writeoff_receipt_unverifiable")
        if run_id is None or data.get("agent_run_id") == run_id:
            result[data["request_id"]] = amount
    return result
