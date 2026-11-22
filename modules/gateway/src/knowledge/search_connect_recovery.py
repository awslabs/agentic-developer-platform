"""Operator-reviewed recovery of an exact, proven unsubmitted search.

This is not an HTTP endpoint or automatic timeout reconciliation. The operator
must review the original Gateway transport evidence and supply its SHA-256;
time correlation alone is not a trusted provider receipt. Runtime gates, native
attempts and any contradictory usage refuse this legacy-only recovery.
"""

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import or_, select, text

from src.budget.enforcement_settings import BudgetAccountingGap
from src.budget.project_budget import project_target
from src.budget.settlement import lock_legacy_metering_gates
from src.knowledge.search_billing import TOOL, SearchPrice
from src.products.models import ProjectRun
from src.shared.models.audit import AuditLog
from src.shared.models.budget import BudgetSettlementReceipt
from src.shared.models.metering import MeteringAttempt, MeteringLegacyAdmission, MeteringScopeAlias, MeteringScopeGate
from src.shared.models.usage import UsageLog

EVENT = "knowledge_search_not_sent_recovery"
PREFIXES = ("", "pending:", "retained:", "bounded:", "unbounded:")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def validate_transport(records, gateway_request_id, activity):
    """Check the reviewed log's structural evidence; provenance is operator-owned."""
    scoped = [r for r in records if r.get("request_id") == gateway_request_id]
    starts = [r for r in scoped if r.get("event") == "request_start"]
    ends = [r for r in scoped if r.get("event") == "request_end"]
    failures = [r for r in scoped if r.get("message") == "Knowledge content search unavailable"]
    reserved = [r for r in scoped if r.get("BudgetReservationOutcome") == 1 and r.get("outcome") == "reserved"]
    if len(starts) != 1 or len(ends) != 1 or len(failures) != 1 or len(reserved) != 1:
        raise ValueError("One complete original transport attempt is required")
    start, end, failure = starts[0], ends[0], failures[0]
    if start.get("path") != "/v1/chat/data/tools/call" or end.get("path") != start["path"] or end.get("status_code") != 503:
        raise ValueError("Original failed Chat tool request is required")
    trace = failure.get("exc_info", "")
    if not all(
        s in trace
        for s in ("in forward_door", "in _connect", "in connect_tcp", "asyncio.exceptions.CancelledError", "raise TimeoutError from exc_val")
    ):
        raise ValueError("Original pre-HTTP connection cancellation stack is required")
    if any(s in trace for s in ("in _send_request_headers", "in _send_request_body", "in _receive_response_headers", "ReadTimeout", "WriteTimeout")):
        raise ValueError("The trace does not prove an unsubmitted request")
    arrived = datetime.fromisoformat(activity["arrived_at"]).timestamp()
    reservation_time = reserved[0]["_aws"]["Timestamp"] / 1000
    if abs(arrived - reservation_time) > 0.1:
        raise ValueError("Reviewed activity and transport admission do not correlate")
    if not datetime.fromisoformat(start["timestamp"]).timestamp() <= arrived < datetime.fromisoformat(end["timestamp"]).timestamp():
        raise ValueError("Activity is outside the original transport attempt")


async def recover(sessions, reservations, activity_service, *, request, records, source, actor_id, apply=False, expected_snapshot=None):
    if not actor_id or not request["reason"].strip() or len(request["reason"]) > 1000 or (apply and not expected_snapshot):
        raise ValueError("Operator, reason and reviewed snapshot are required")
    tenant, rid = request["tenant_id"], request["request_id"]
    # The launch/teardown/terminal are read afresh from the protected authority
    # table, not supplied by the worker or the operator's evidence JSON.
    launch, teardown, terminal = source["launch"], source["teardown"], source["terminal"]
    if (
        launch["run_id"] != request["run_id"]
        or launch["tenant_id"] != tenant
        or not teardown.get("exited_at")
        or not teardown.get("removed_at")
        or terminal["terminal"].get("terminal") is not True
        or terminal["terminal"].get("run_id") != request["run_id"]
    ):
        raise ValueError("Original stopped Chat run is required")
    for key, value in {
        "tenant_id": tenant,
        "run_id": request["run_id"],
        "session_id": launch["session_id"],
        "pod_uid": launch["sandbox_uid"],
        "image_digest": launch["image_digest"],
        "attempt": launch["attempt"],
        "lease_generation": launch["lease_generation"],
    }.items():
        if teardown.get("binding", {}).get(key) != value:
            raise ValueError("Original sandbox teardown binding differs")
    if launch.get("session_run_id") is not None:
        raise ValueError("Persistent sessions require their own recovery path")
    activity = activity_service.read(rid)
    for key, value in {
        "request_id": rid,
        "receipt_id": rid,
        "tenant_id": tenant,
        "user_id": launch["user_id"],
        "team_id": launch["team_id"],
        "tool_name": TOOL,
        "channel": "tool",
    }.items():
        if activity.get(key) != value:
            raise ValueError("Original search activity attribution differs")
    validate_transport(records, request["gateway_request_id"], activity)
    audit_id = str(uuid5(NAMESPACE_URL, f"{EVENT}:{tenant}:{rid}"))
    target = project_target(tenant, request["project_id"])
    client = await reservations._get_client()
    async with sessions() as db, db.begin():
        if db.bind.dialect.name == "postgresql":
            if apply:
                await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:id,0))"), {"id": audit_id})
            else:
                await db.execute(text("SET TRANSACTION READ ONLY"))
        if apply:
            await lock_legacy_metering_gates(db, org_id=tenant, root_user_id=launch["user_id"], human_root=True)
        aliases = select(MeteringScopeAlias.scope_key).where(
            MeteringScopeAlias.alias_kind == "person_user", MeteringScopeAlias.stable_alias == launch["user_id"]
        )
        if await db.scalar(
            select(MeteringScopeGate.scope_key)
            .where(MeteringScopeGate.activation == "active", or_(MeteringScopeGate.tenant_id == tenant, MeteringScopeGate.scope_key.in_(aliases)))
            .limit(1)
        ):
            raise ValueError("Native metering gate requires its own recovery")
        for model in (MeteringAttempt, MeteringLegacyAdmission):
            if await db.scalar(select(model).where(model.tenant_id == tenant, model.request_id == rid).limit(1)):
                raise ValueError("Native attempt requires its own recovery")
        for model in (BudgetSettlementReceipt, UsageLog):
            if await db.scalar(select(model).where(model.request_id == rid).limit(1)):
                raise ValueError("Usage or settlement contradicts an unsubmitted search")
        attribution = await db.get(ProjectRun, (tenant, request["run_id"]))
        if (
            not attribution
            or attribution.project_id != request["project_id"]
            or attribution.owner_user_id != launch["user_id"]
            or attribution.flow_id
        ):
            raise ValueError("Original standalone Project attribution differs")
        audit = await db.get(AuditLog, audit_id)
        fields = dict(zip(PREFIXES, await client.hmget(target.key(), [p + rid for p in PREFIXES]), strict=True))
        prior = await client.get(target.key() + ":settled:" + rid)
        gap = await db.get(BudgetAccountingGap, rid)
        if gap:
            raise ValueError("A durable accounting gap requires its own recovery path")
        if await client.hget(target.key(), "__initialized__") != "0:1000000000000000":
            raise ValueError("Original Project meter is not initialized")
        original = request["original_fields"]
        if set(original) != set(PREFIXES) or original["bounded:"] is not None or original["unbounded:"] is not None:
            raise ValueError("Exact original pending Project fields are required")
        cost, expiry = map(Decimal, original[""].split(":"))
        if (
            cost != Decimal(str(activity["estimated_cost_usd"]))
            or cost != SearchPrice.load().ceiling
            or original["retained:"] != f"0:{original[''].split(':')[1]}"
            or not original["pending:"]
        ):
            raise ValueError("Original bounded search reservation differs")
        if not expiry.is_finite() or expiry <= datetime.now(UTC).timestamp():
            raise ValueError("Original hold is expired or invalid")
        if not audit:
            if fields != original or prior is not None or activity.get("accounting_status") != "pending":
                raise ValueError("Original pending hold changed")
        elif not ((fields == original and prior is None) or (all(v is None for v in fields.values()) and prior == "0")):
            raise ValueError("Recovery state differs from original hold or exact zero receipt")
        plan = {
            "version": 1,
            "request": request,
            "source_sha256": digest(source),
            "records_sha256": digest(records),
            "actor_id": actor_id,
            "disposition": "operator_verified_not_dispatched",
            "actual_usd": "0",
            "new_debit": False,
        }
        snapshot = digest(plan)
        if expected_snapshot is not None and expected_snapshot != snapshot:
            raise ValueError("Reviewed recovery snapshot is stale")
        if audit and (
            audit.org_id != tenant or audit.event_type != EVENT or audit.actor_id != actor_id or audit.details != {**plan, "snapshot": snapshot}
        ):
            raise ValueError("Existing recovery audit differs")
        result = {"status": "preview", "snapshot": snapshot, "audit_id": audit_id, "plan": plan}
        if not apply:
            return result
        if not audit:
            db.add(AuditLog(id=audit_id, org_id=tenant, actor_id=actor_id, event_type=EVENT, details={**plan, "snapshot": snapshot}))
    # Durable attestation precedes the maintained exact-request release. No
    # debit, balance overwrite or removal of an unrelated marker is permitted.
    await reservations.release_project_receipt(rid, Decimal(0), target)
    proof = await client.get(target.key() + ":settled:" + rid)
    if proof != "0" or any(await client.hmget(target.key(), [p + rid for p in PREFIXES])):
        raise ValueError("Audit committed; exact release is unconfirmed. Resume the same snapshot")
    decision = SearchPrice.load().decision(type("Context", (), {"org_id": tenant})(), rid, 0)
    activity_service.record_tool_accounting(
        receipt_id=rid, tenant_id=tenant, user_id=launch["user_id"], tool=TOOL, status="not_started", decision=decision.to_dict()
    )
    return {**result, "status": "complete"}
