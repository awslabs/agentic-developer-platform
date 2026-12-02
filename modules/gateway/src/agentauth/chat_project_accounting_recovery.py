"""Audited scope repair for already-debited, measured, stopped Chat requests.

No provider call, new debit, estimate or global reconciliation is permitted.
SQL scope attachment and its audit commit together. The native exact-request
Project reconciler is repeatable after an interruption between SQL and Redis.
"""

import hashlib
import json
from datetime import UTC, timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from boto3.dynamodb.types import TypeDeserializer
from sqlalchemy import or_, select, text

from pricing_policy.policy import verify_pricing_decision
from src.agentauth.chat_capability import ChatLaunch
from src.budget.project_budget import project_target
from src.budget.reservations import ReservationTarget
from src.budget.settlement import lock_legacy_metering_gates, settle_usage
from src.products.models import ProjectRun
from src.shared.models.audit import AuditLog
from src.shared.models.budget import BudgetSettlementReceipt
from src.shared.models.metering import MeteringAttempt, MeteringLegacyAdmission, MeteringScopeAlias, MeteringScopeGate
from src.shared.models.usage import UsageLog

EVENT = "chat_project_receipt_scope_repaired"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


class ChatAccountingEvidence:
    def __init__(self, client, table):
        self.client, self.table = client, table

    def read(self, run_id, operation_id):
        result = {}
        for name, pk, sk in (
            ("launch", f"CHAT-LAUNCH#{run_id}", "LAUNCH"),
            ("teardown", f"CHAT-LAUNCH#{run_id}", "TEARDOWN"),
            ("terminal", f"CHAT-DELIVERY#{run_id}", "TERMINAL"),
            ("operation", f"CHAT-MODEL#{run_id}", f"OP#{operation_id}"),
        ):
            item = self.client.get_item(TableName=self.table, Key={"pk": {"S": pk}, "sk": {"S": sk}}, ConsistentRead=True).get("Item")
            if not item:
                raise ValueError("Original protected Chat evidence is missing")
            decoded = {k: TypeDeserializer().deserialize(v) for k, v in item.items()}
            # Delivery status/queue receipt may progress independently; its document is immutable.
            result[name] = json.loads(decoded["document"]) if "document" in decoded else decoded
        return result


def validate_evidence(source, *, tenant_id, run_id, operation_id, usage, receipt, attribution):
    launch = ChatLaunch.model_validate(source["launch"])
    op, teardown, terminal_doc = source["operation"], source["teardown"], source["terminal"]
    terminal, delivery = terminal_doc["terminal"], terminal_doc["delivery"]
    request_id = "chat-" + hashlib.sha256(f"{run_id}\0{operation_id}".encode()).hexdigest()
    if launch.tenant_id != tenant_id or launch.run_id != run_id or launch.session_run_id is not None:
        raise ValueError("Only the exact original ephemeral Chat launch is supported")
    if not teardown.get("exited_at") or not teardown.get("removed_at"):
        raise ValueError("Original Chat sandbox removal is unconfirmed")
    for key, expected in {
        "tenant_id": tenant_id,
        "run_id": run_id,
        "session_id": launch.session_id,
        "pod_uid": launch.sandbox_uid,
        "image_digest": launch.image_digest,
        "attempt": launch.attempt,
        "lease_generation": launch.lease_generation,
        "credential_epoch": launch.credential_epoch,
    }.items():
        if teardown["binding"].get(key) != expected:
            raise ValueError("Chat teardown binding differs from launch")
    for record in (op, terminal):
        for key in ("run_id", "session_id", "sandbox_uid", "lease_generation"):
            if record.get(key) != getattr(launch, key):
                raise ValueError("Chat model or terminal binding differs from launch")
    if (
        terminal.get("outcome") != "completed"
        or terminal.get("terminal") is not True
        or terminal.get("accounting_status") != "settled"
        or terminal.get("retryable") is not False
        or terminal.get("automatic_replay_permitted") is not False
        or terminal.get("attempt") != launch.attempt
        or op.get("operation_id") != operation_id
        or op.get("status") != "confirmed"
        or op.get("handoff") != "confirmed"
        or op.get("usage_logged") is not True
        or op.get("reservation_status") != "settled"
        or op.get("automatic_replay_permitted") is not False
        or not op.get("provider_request_id")
    ):
        raise ValueError("Only completed, measured and already-settled Chat usage is supported")
    for key in ("tenant_id", "user_id", "team_id", "session_id", "run_id"):
        if delivery.get(key) != getattr(launch, key):
            raise ValueError("Chat delivery attribution differs from launch")
    if (
        usage is None
        or receipt is None
        or attribution is None
        or usage.org_id != tenant_id
        or receipt.org_id != tenant_id
        or attribution.tenant_id != tenant_id
        or usage.request_id != request_id
        or receipt.request_id != request_id
        or attribution.run_id != run_id
        or usage.user_id != launch.user_id
        or receipt.user_id != launch.user_id
        or attribution.owner_user_id != launch.user_id
        or usage.agent_run_id != run_id
        or usage.product_id != attribution.product_id
        or usage.project_id != attribution.project_id
        or not usage.product_id
        or not usage.project_id
        or usage.flow_id is not None
        or attribution.flow_id is not None
        or usage.account_type != "human"
        or usage.status_code != 200
        or usage.team_id != launch.team_id
        or usage.model != op["model_id"]
        or usage.provider_request_id != op["provider_request_id"]
        or usage.pricing_decision != op.get("pricing_decision")
    ):
        raise ValueError("Original SQL usage, debit and immutable Project attribution must agree")
    decision = op["pricing_decision"]
    cost = verify_pricing_decision(decision, request_id=request_id, org_id=tenant_id)
    measured = decision["usage"]
    if (
        decision.get("confidence") != "verified"
        or measured.get("valid") is not True
        or cost <= 0
        or cost != usage.cost_usd
        or cost != receipt.cost_usd
        or Decimal(op["usage"]["estimated_usd"]) != cost
        or usage.input_tokens != measured["total_input_tokens"]
        or usage.output_tokens != measured["output_tokens"]
        or op["usage"]["input_tokens"] != measured["total_input_tokens"]
        or op["usage"]["output_tokens"] != measured["output_tokens"]
        # Historical Chat logged no cache columns. Only verified zero cache can disambiguate them.
        or any(measured[k] != (getattr(usage, k) or 0) for k in ("cache_read_input_tokens", "cache_creation_input_tokens"))
        or receipt.total_tokens != measured["total_input_tokens"] + measured["output_tokens"]
    ):
        raise ValueError("Original measured usage and price must exactly match the existing debit")
    timestamp = usage.timestamp.replace(tzinfo=UTC) if usage.timestamp.tzinfo is None else usage.timestamp.astimezone(UTC)
    if timestamp.timestamp() > min(int(teardown["exited_at"]), int(terminal["finalized_at"])):
        raise ValueError("Usage timestamp is later than the original stopped run")
    targets = [ReservationTarget(**{**row, "headroom_usd": Decimal(row["headroom_usd"])}) for row in op["reservation_targets"]]
    target = project_target(tenant_id, attribution.project_id)
    if len({t.key() for t in targets}) != len(targets) or any(t.org_id != tenant_id for t in targets):
        raise ValueError("Original reservation targets are ambiguous")
    projects = [t for t in targets if t.entity_type == "project"]
    if len(projects) != 1 or projects[0].key() != target.key() or not projects[0].require_initialization or not projects[0].retain_until_settlement:
        raise ValueError("Exact retained Project reservation is required")
    entities = sorted({(t.entity_type, t.entity_id) for t in targets if t.entity_type != "run"})
    expected_entities = sorted(
        (kind, identity)
        for kind, identity in (
            ("user", launch.user_id),
            ("team", usage.team_id),
            ("department", usage.department_id),
            ("org", tenant_id),
            ("project", usage.project_id),
        )
        if identity
    )
    if entities != expected_entities:
        raise ValueError("Unsupported or mismatched original accounting hierarchy")
    day = timestamp.date()
    periods = {"daily": day.isoformat(), "weekly": (day - timedelta(days=day.weekday())).isoformat(), "monthly": day.replace(day=1).isoformat()}
    for t in targets:
        if t.entity_type == "project":
            continue
        if t.entity_type == "run":
            if t.entity_id != run_id or t.period_type != "run" or t.period_start != "lifetime":
                raise ValueError("Foreign run reservation")
        elif periods.get(t.period_type) != t.period_start:
            raise ValueError("Reservation day differs from original debit")
    allocation = hashlib.sha256(json.dumps([day.isoformat(), entities], separators=(",", ":")).encode()).hexdigest()
    if receipt.allocation_key != allocation:
        raise ValueError("Original allocation differs from the recorded debit")
    return launch, target, timestamp, entities, cost


async def reconcile_chat_project_receipt(
    sessions,
    evidence,
    reservations,
    *,
    tenant_id,
    run_id,
    operation_id,
    actor_id,
    reason,
    apply=False,
    expected_snapshot=None,
):
    if not actor_id or not reason.strip() or len(reason) > 1000 or (apply and not expected_snapshot):
        raise ValueError("An operator, reason and exact reviewed apply snapshot are required")
    request_id = "chat-" + hashlib.sha256(f"{run_id}\0{operation_id}".encode()).hexdigest()
    audit_id = str(uuid5(NAMESPACE_URL, f"{EVENT}:{tenant_id}:{request_id}"))
    source = evidence.read(run_id, operation_id)
    async with sessions() as db, db.begin():
        if not apply and db.bind.dialect.name == "postgresql":
            await db.execute(text("SET TRANSACTION READ ONLY"))
        if not apply:
            aliases = select(MeteringScopeAlias.scope_key).where(
                MeteringScopeAlias.alias_kind == "person_user", MeteringScopeAlias.stable_alias == source["launch"]["user_id"]
            )
            if await db.scalar(
                select(MeteringScopeGate.scope_key)
                .where(
                    MeteringScopeGate.activation == "active",
                    or_(MeteringScopeGate.tenant_id == tenant_id, MeteringScopeGate.scope_key.in_(aliases)),
                )
                .limit(1)
            ):
                raise ValueError("Active metering gate requires its own recovery path")
        if apply:
            await lock_legacy_metering_gates(db, org_id=tenant_id, root_user_id=source["launch"]["user_id"], human_root=True)
        query = select(BudgetSettlementReceipt).where(BudgetSettlementReceipt.org_id == tenant_id, BudgetSettlementReceipt.request_id == request_id)
        receipt = await db.scalar(query.with_for_update() if apply else query)
        usage = (await db.scalars(select(UsageLog).where(UsageLog.org_id == tenant_id, UsageLog.request_id == request_id))).one_or_none()
        attribution = await db.get(ProjectRun, (tenant_id, run_id))
        launch, target, timestamp, entities, cost = validate_evidence(
            source,
            tenant_id=tenant_id,
            run_id=run_id,
            operation_id=operation_id,
            usage=usage,
            receipt=receipt,
            attribution=attribution,
        )
        for model in (MeteringAttempt, MeteringLegacyAdmission):
            if await db.scalar(select(model).where(model.tenant_id == tenant_id, model.request_id == request_id).limit(1)):
                raise ValueError("Native metering attempt/admission requires its own recovery path")
        client = await reservations._get_client()
        anchor, retained = await client.hmget(target.key(), ["__initialized__", "retained:" + request_id])
        prior_proof = await client.get(target.key() + ":settled:" + request_id)
        if anchor is None or (retained is None and prior_proof is None) or (prior_proof is not None and Decimal(prior_proof) != cost):
            raise ValueError("Original Project hold or exact settlement proof is unavailable")
        audit = await db.get(AuditLog, audit_id)
        original_scopes = sorted(receipt.reservation_scope_keys or [])
        if audit:
            if audit.org_id != tenant_id or audit.event_type != EVENT or audit.actor_id != actor_id or audit.details["reason"] != reason:
                raise ValueError("Existing recovery audit attribution differs")
            original_scopes = audit.details["original_scopes"]
            if sorted(receipt.reservation_scope_keys or []) != sorted(set(original_scopes) | {target.key()}):
                raise ValueError("Receipt changed after recovery audit")
        elif target.key() in original_scopes:
            raise ValueError("Project scope is already present without this recovery audit")
        plan = {
            "version": 1,
            "tenant_id": tenant_id,
            "request_id": request_id,
            "run_id": run_id,
            "operation_id": operation_id,
            "product_id": attribution.product_id,
            "project_id": attribution.project_id,
            "source_sha256": digest(source),
            "usage_sha256": digest({column.name: getattr(usage, column.name) for column in usage.__table__.columns}),
            "attribution_sha256": digest({column.name: getattr(attribution, column.name) for column in attribution.__table__.columns}),
            "allocation_key": receipt.allocation_key,
            "actual_usd": str(cost),
            "total_tokens": receipt.total_tokens,
            "receipt_created_at": str(receipt.created_at),
            "original_scopes": original_scopes,
            "actor_id": actor_id,
            "reason": reason,
            "new_debit": False,
        }
        snapshot = digest(plan)
        if audit and audit.details != {**plan, "snapshot": snapshot}:
            raise ValueError("Original evidence changed after recovery audit")
        if expected_snapshot is not None and snapshot != expected_snapshot:
            raise ValueError("Reviewed recovery snapshot is stale")
        result = {
            "status": "preview",
            "snapshot": snapshot,
            "request_id": request_id,
            "actual_usd": str(cost),
            "new_debit": False,
            "audit_id": audit_id,
            "plan": plan,
        }
        if not apply:
            return result
        if digest(evidence.read(run_id, operation_id)) != plan["source_sha256"]:
            raise ValueError("Protected original evidence changed during recovery")
        # A locked existing receipt is mandatory; this replay must never create a debit.
        if await settle_usage(
            db,
            org_id=tenant_id,
            request_id=request_id,
            user_id=launch.user_id,
            cost=cost,
            total_tokens=receipt.total_tokens,
            entities=entities,
            timestamp=timestamp,
            reservation_scope_keys=[target.key()],
        ):
            raise ValueError("Recovery cannot create a new debit")
        if audit is None:
            db.add(AuditLog(id=audit_id, org_id=tenant_id, event_type=EVENT, actor_id=actor_id, details={**plan, "snapshot": snapshot}))
    # Commit the durable scoped receipt BEFORE the ordinary request-specific release.
    # Native checks may independently finish this step; retries are idempotent.
    await reservations.release_project_receipt(request_id, cost, target)
    client = await reservations._get_client()
    proof = await client.get(target.key() + ":settled:" + request_id)
    remaining = await client.hmget(target.key(), [prefix + request_id for prefix in ("", "pending:", "bounded:", "unbounded:", "retained:")])
    if proof is None or Decimal(proof) != cost or any(value is not None for value in remaining):
        raise ValueError("Scoped SQL receipt committed; exact Project settlement remains unconfirmed. Resume the same snapshot.")
    return {**result, "status": "complete"}
