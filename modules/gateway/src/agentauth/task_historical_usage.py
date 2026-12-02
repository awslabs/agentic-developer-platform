"""Ordinary usage writers for audited, stopped-Task accounting recovery.

This internal adapter does not authorize recovery, replay a provider request, or
settle Redis/Task state. Its caller owns the immutable recovery audit and CAS.
Historical identity reconstruction is explicit; current identity lookups alone
are never substituted for an original accounting context.
"""

import asyncio
import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from botocore.exceptions import ClientError
from sqlalchemy import select

from pricing_policy.policy import PricingDecision, canonical_billing_model_id, verify_pricing_decision
from src.agentauth.task_budget import _restore_target
from src.chat_logging.schemas import ChatLog, ChatLogRequest, ChatLogResponse, ScrubbingMetadata, UsageInfo
from src.chat_logging.service import ChatLoggingService
from src.products.models import ProjectRun
from src.products.work_scope import ProjectAttribution
from src.shared.models.budget import BudgetSettlementReceipt
from src.shared.models.metering import MeteringAttempt
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Department, Team, TeamMembership, User
from src.shared.models.usage import UsageLog
from src.shared.schemas.auth import TokenContext
from src.usage.service import UsageService

_MAX_EVENT_BYTES = 262144


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _time(value):
    result = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        # SQLite drops timezone information on persisted UTC DateTime columns.
        result = result.replace(tzinfo=UTC)
    return result.astimezone(UTC)


def _row(row, fields):
    if row is None:
        return None
    return {key: _time(value).isoformat() if isinstance(value := getattr(row, key), datetime) else value for key in fields.split()}


def _unchanged(row, cutoff):
    if not row or not row.get("created_at") or _time(row["created_at"]) > cutoff:
        raise ValueError("Historical attribution row did not predate Task admission")
    if row.get("updated_at") and _time(row["updated_at"]) > cutoff:
        raise ValueError("Historical attribution changed after Task admission")


def _basis(task, grant, operation):
    names = ("task_id", "invocation_id", "generation", "runtime_attempt_id", "scope")
    if any(grant.get(k) != task.get(k) or operation.get(k) != task.get(k) for k in names if k != "scope"):
        raise ValueError("Historical accounting Task/grant/operation binding differs")
    scope = task["scope"]
    if operation.get("scope") != scope or any(grant.get(k) != scope[k] for k in ("tenant", "canonical_principal")):
        raise ValueError("Historical accounting scope differs")
    principal = scope.get("canonical_principal", "")
    if not principal.startswith("human:") or not principal.removeprefix("human:"):
        raise ValueError("Historical accounting requires a canonical human owner")
    if operation.get("operation_status") != "confirmed" or operation.get("handoff") != "confirmed":
        raise ValueError("Historical accounting requires confirmed provider completion")
    if operation.get("model_id") != grant["model_binding"].get("model_id") or not operation.get("provider_request_id"):
        raise ValueError("Historical provider/model evidence is incomplete")
    created, claimed, completed = (_time(v) for v in (task["created_at"], operation["claimed_at"], operation["completed_at"]))
    if not created <= claimed <= completed or claimed.date() != completed.date():
        raise ValueError("Original accounting day is ambiguous")
    return {
        **{name: task[name] for name in names},
        "generation": int(task["generation"]),
        "created_at": created.isoformat(),
        "claimed_at": claimed.isoformat(),
        "completed_at": completed.isoformat(),
        "turn_id": operation["turn_id"],
        "request_digest": operation["request_digest"],
        "provider_request_id": operation["provider_request_id"],
        "model_id": operation["model_id"],
        "transport": grant["model_binding"]["transport"],
        "work_scope": copy.deepcopy(grant["input"].get("work_scope")),
    }


class HistoricalTaskUsageWriter:
    """SQL/S3 adapter; construction, preview and verify never perform writes."""

    def __init__(self, db, chat_logging=None):
        self.db = db
        self.chat = chat_logging if chat_logging is not None else ChatLoggingService()

    async def _proof(self, basis):
        tenant = basis["scope"]["tenant"]
        owner = basis["scope"]["canonical_principal"].removeprefix("human:")
        cutoff = _time(basis["created_at"])
        attempt = await self.db.get(MeteringAttempt, (tenant, basis["turn_id"]), populate_existing=True)
        # Prepared attempts have their own admission/final-receipt protocol.
        # This legacy adapter must not settle one around its native gates.
        if attempt is not None:
            raise ValueError("Prepared metering attempt requires its native receipt recovery")
        user = _row(await self.db.get(User, owner, populate_existing=True), "id org_id team_id created_at updated_at")
        membership = await self.db.scalar(
            select(TenantMembership)
            .where(TenantMembership.user_id == owner, TenantMembership.tenant_id == tenant)
            .execution_options(populate_existing=True)
        )
        membership = _row(membership, "user_id tenant_id revoked_at created_at updated_at")
        rows = (
            await self.db.scalars(
                select(TeamMembership)
                .where(TeamMembership.user_id == owner, TeamMembership.org_id == tenant)
                .order_by(TeamMembership.team_id)
                .execution_options(populate_existing=True)
            )
        ).all()
        teams = [_row(row, "user_id org_id team_id is_primary created_at updated_at") for row in rows]
        primary = [row for row in teams if row["is_primary"] is True]
        if len(primary) != 1:
            raise ValueError("Original primary membership is unavailable or ambiguous")
        team = _row(await self.db.get(Team, primary[0]["team_id"], populate_existing=True), "id org_id department_id created_at updated_at")
        department = _row(
            await self.db.get(Department, team["department_id"], populate_existing=True) if team else None,
            "id org_id created_at updated_at",
        )
        for row in (user, membership, *teams, team, department):
            _unchanged(row, cutoff)
        if any(row["org_id"] != tenant for row in (user, team, department)) or user["team_id"] != team["id"] or membership["revoked_at"] is not None:
            raise ValueError("Historical owner/team/tenant attribution differs")
        project = _row(
            await self.db.get(ProjectRun, (tenant, basis["invocation_id"]), populate_existing=True),
            "tenant_id run_id product_id project_id relationship_revision owner_user_id flow_id parent_run_id created_at",
        )
        work_scope = basis["work_scope"]
        if work_scope:
            if (
                not project
                or any(project[k] != work_scope[k] for k in ("tenant_id", "product_id", "project_id", "relationship_revision"))
                or project["owner_user_id"] != owner
                or project["flow_id"] != work_scope.get("flow_id")
                or project["parent_run_id"] is not None
                or not _time(basis["created_at"]) <= _time(project["created_at"]) <= _time(basis["completed_at"]) + timedelta(seconds=1)
            ):
                raise ValueError("Original immutable ProjectRun attribution differs")
        elif project is not None:
            raise ValueError("Unexpected historical ProjectRun attribution")
        proof = {
            "source": "preexisting-primary-membership-reconstruction-v1",
            "timestamp_invariant": "ordinary-ORM-identity-mutations-update-updated_at",
            "cutoff": basis["created_at"],
            "user": user,
            "tenant_membership": membership,
            "team_memberships": teams,
            "team": team,
            "department": department,
            "project_run": project,
        }
        return {**proof, "content_sha256": _digest(proof)}

    def _build(self, basis, decision, targets, proof):
        tenant, owner = basis["scope"]["tenant"], proof["user"]["id"]
        amount = verify_pricing_decision(decision, request_id=basis["turn_id"], org_id=tenant)
        if decision["confidence"] != "verified" or decision["usage"].get("valid") is not True or amount <= 0:
            raise ValueError("Historical usage requires a verified positive pricing decision")
        if decision["routing"].get("original_model_id") != basis["model_id"] or decision["routing"].get(
            "billing_model_id"
        ) != canonical_billing_model_id(basis["model_id"]):
            raise ValueError("Historical pricing model differs")
        project = proof["project_run"]
        attribution = (
            {k: project[k] for k in ("tenant_id", "product_id", "project_id", "relationship_revision", "run_id", "flow_id")} if project else None
        )
        timestamp = _time(basis["claimed_at"])
        identities = {"user": owner, "org": tenant, "team": proof["team"]["id"], "department": proof["department"]["id"]}
        if project:
            identities["project"] = project["project_id"]
        periods = {
            "daily": timestamp.date().isoformat(),
            "weekly": (timestamp.date() - timedelta(days=timestamp.weekday())).isoformat(),
            "monthly": timestamp.date().replace(day=1).isoformat(),
        }
        scoped_targets, all_keys, run_count, project_count = [], set(), 0, 0
        for row in targets:
            target = _restore_target(row["target"])
            fields = row["fields"]
            if target.key() in all_keys or not isinstance(fields, list) or len(fields) != 5 or fields[0] is None:
                raise ValueError("Original reservation inventory is incomplete or duplicated")
            all_keys.add(target.key())
            if target.entity_type == "run":
                if (
                    target.org_id != "task-qualification"
                    or target.entity_id != "task:" + basis["task_id"]
                    or target.period_type != "qualification"
                    or target.period_start != "task-api-v1"
                    or not target.require_initialization
                ):
                    raise ValueError("Original per-Task reservation differs")
                run_count += 1
                # This independent Task allowance is settled by the recovery
                # orchestrator, outside the tenant's ordinary usage tracker.
                continue
            if target.org_id != tenant or identities.get(target.entity_type) != target.entity_id:
                raise ValueError("Original reservation attribution differs")
            if target.entity_type == "project":
                if target.period_type != "run" or target.period_start != "1970-01-01" or not target.require_initialization or fields[4] is None:
                    raise ValueError("Original Project reservation differs")
                project_count += 1
            elif periods.get(target.period_type) != target.period_start:
                raise ValueError("Original reservation accounting period differs")
            scoped_targets.append(row["target"])
        if run_count != 1 or project_count != bool(project):
            raise ValueError("Original Task/Project reservation inventory is incomplete")
        scope_keys = sorted(
            target.key()
            for item in scoped_targets
            if (target := _restore_target(item)).require_initialization or target.entity_type in {"run", "chain"}
        )
        counters = decision["usage"]
        usage = {
            "input_tokens": counters["total_input_tokens"],
            "output_tokens": counters["output_tokens"],
            "cache_read_input_tokens": counters["cache_read_input_tokens"],
            "cache_creation_input_tokens": counters["cache_creation_input_tokens"],
        }
        latency_ms = int((_time(basis["completed_at"]) - timestamp).total_seconds() * 1000)
        recovery = {
            "version": 1,
            "agent_run_id": basis["invocation_id"],
            "graph_address": None,
            "status_code": 200,
            "project_attribution": attribution,
            "reservation_scope_keys": scope_keys,
            "historical_attribution": {"source": proof["source"], "content_sha256": proof["content_sha256"]},
            "timestamp_basis": (
                "original-model-claimed-at-same-UTC-day-as-admission-and-completion"
                if _time(basis["created_at"]).date() == timestamp.date()
                else "original-model-claimed-at-same-UTC-day-as-completion"
            ),
            "latency_basis": "completed-at-minus-claimed-at-second-resolution",
        }
        event = {
            "request_id": basis["turn_id"],
            "timestamp": timestamp.isoformat(),
            "org_id": tenant,
            "user_id": owner,
            "team_id": identities["team"],
            "department_id": identities["department"],
            "root_human_id": "",
            "account_type": "human",
            "model": basis["model_id"],
            "api_format": counters["api_format"],
            "latency_ms": latency_ms,
            "response_body": {"usage": usage},
            "pricing_decision": decision,
            "usage_recovery": recovery,
        }
        if (basis["transport"], event["api_format"]) not in {("openai_responses", "openai"), ("anthropic_messages", "anthropic")}:
            raise ValueError("Historical writer requires matching captured Responses or Messages usage")
        document = ChatLog(
            **{
                k: event[k]
                for k in (
                    "request_id",
                    "timestamp",
                    "org_id",
                    "user_id",
                    "team_id",
                    "department_id",
                    "root_human_id",
                    "account_type",
                    "model",
                    "api_format",
                    "latency_ms",
                    "pricing_decision",
                    "usage_recovery",
                )
            },
            request=ChatLogRequest(),
            response=ChatLogResponse(model=basis["model_id"], usage=UsageInfo(**usage)),
            scrubbing=ScrubbingMetadata(level="off"),
        ).model_dump(mode="json")
        writer = self.chat._get_s3_writer()
        if not writer._bucket_name:
            raise ValueError("Ordinary usage tracker transport is unavailable")
        allocation = [timestamp.date().isoformat(), sorted((kind, identity) for kind, identity in identities.items())]
        receipt = {
            "org_id": tenant,
            "request_id": basis["turn_id"],
            "user_id": owner,
            "cost_usd": str(amount),
            "total_tokens": counters["total_input_tokens"] + counters["output_tokens"],
            "allocation_key": hashlib.sha256(json.dumps(allocation, separators=(",", ":")).encode()).hexdigest(),
            "reservation_scope_keys": scope_keys or None,
        }
        plan = {
            "version": 1,
            "basis": basis,
            "decision": decision,
            "targets": targets,
            "attribution_proof": proof,
            "tenant_targets": scoped_targets,
            "event": event,
            "document": document,
            "receipt": receipt,
            "s3_bucket": writer._bucket_name,
            "s3_key": writer.generate_s3_key(tenant, owner, basis["turn_id"], timestamp),
        }
        return {**plan, "content_sha256": _digest(plan)}

    async def preview(self, task, grant, operation, decision, targets):
        basis = _basis(task, grant, operation)
        proof = await self._proof(basis)
        plan = self._build(basis, copy.deepcopy(decision), copy.deepcopy(targets), proof)
        await self._sql(plan, required=False)
        await self._event(plan, required=False)
        return plan

    async def _validate(self, plan):
        # Rebuild every derived field and read the source facts again. A plan's
        # hash is a drift diagnostic, never the caller's recovery authority.
        proof = await self._proof(plan["basis"])
        if self._build(plan["basis"], plan["decision"], plan["targets"], proof) != plan:
            raise ValueError("Historical accounting plan or attribution proof changed")

    def _context(self, plan):
        event = plan["event"]
        context = TokenContext(
            **{k: event[k] for k in ("org_id", "user_id", "team_id", "department_id", "account_type")},
            expires_at=_time(plan["basis"]["completed_at"]),
        )
        context._budget_request_timestamp = _time(event["timestamp"])
        scope = event["usage_recovery"]["project_attribution"]
        context._project_attribution = ProjectAttribution(**scope) if scope else None
        context._budget_admission_targets = [_restore_target(t) for t in plan["tenant_targets"]]
        return context

    def _usage_kwargs(self, plan):
        event, basis = plan["event"], plan["basis"]
        return {
            "model": basis["model_id"],
            **event["response_body"]["usage"],
            "cost_usd": Decimal(plan["receipt"]["cost_usd"]),
            "latency_ms": event["latency_ms"],
            "status_code": 200,
            "request_id": basis["turn_id"],
            "agent_run_id": basis["invocation_id"],
            "provider_request_id": basis["provider_request_id"],
            "destination_region": plan["decision"]["routing"].get("endpoint_region"),
            "pricing_decision": PricingDecision(**plan["decision"]),
            "reservation_usage_known": True,
        }

    async def _sql(self, plan, *, required):
        receipt = await self.db.get(BudgetSettlementReceipt, (plan["receipt"]["org_id"], plan["receipt"]["request_id"]), populate_existing=True)
        rows = (
            await self.db.scalars(
                select(UsageLog)
                .where(UsageLog.org_id == plan["receipt"]["org_id"], UsageLog.request_id == plan["receipt"]["request_id"])
                .execution_options(populate_existing=True)
            )
        ).all()
        if required and (receipt is None or not rows):
            raise ValueError("Historical SQL usage/settlement receipt is missing")
        if len(rows) > 1 or (rows and receipt is None):
            raise ValueError("Historical SQL diagnostic receipt is inconsistent")
        if receipt:
            for field, expected in plan["receipt"].items():
                actual = getattr(receipt, field)
                if (Decimal(actual) != Decimal(expected)) if field == "cost_usd" else (actual != expected):
                    raise ValueError("Conflicting historical SQL settlement receipt")
        if rows:
            event, row = plan["event"], rows[0]
            scope = event["usage_recovery"]["project_attribution"] or {}
            expected = {k: v for k, v in self._usage_kwargs(plan).items() if k not in {"pricing_decision", "reservation_usage_known"}}
            expected.update({k: event[k] for k in ("org_id", "user_id", "team_id", "department_id", "account_type")})
            expected.update({k: scope.get(k) for k in ("product_id", "project_id", "flow_id")})
            expected.update({"root_human_id": None, "graph_address": None, "bedrock_account_id": None})
            expected.update(UsageService._pricing_revision_for(PricingDecision(**plan["decision"])))
            if _time(row.timestamp) != _time(event["timestamp"]) or any(getattr(row, k) != v for k, v in expected.items()):
                raise ValueError("Conflicting historical SQL usage row")
            if row.chat_log_s3_key not in (None, plan["s3_key"]):
                raise ValueError("Historical SQL usage references another event")
        return {"sql_receipt_present": receipt is not None, "sql_usage_present": bool(rows)}

    async def _event(self, plan, *, required):
        def read():
            try:
                result = self.chat._get_s3_writer()._get_client().get_object(Bucket=plan["s3_bucket"], Key=plan["s3_key"])
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                    return None
                if exc.response.get("Error", {}).get("Code") in {"AccessDenied", "403"}:
                    # S3 hides missing keys from GetObject callers without
                    # bucket-list rights. An exact-prefix list can have its own
                    # narrow grant; never interpret the original 403 as absence.
                    listing = self.chat._get_s3_writer()._get_client().list_objects_v2(Bucket=plan["s3_bucket"], Prefix=plan["s3_key"], MaxKeys=1)
                    if listing.get("KeyCount") == 0 and not listing.get("Contents") and listing.get("IsTruncated") is False:
                        return None
                raise
            body = result["Body"]
            try:
                raw = body.read(_MAX_EVENT_BYTES + 1)
            finally:
                body.close()
            if len(raw) > _MAX_EVENT_BYTES:
                raise ValueError("Historical usage event exceeds bound")
            return json.loads(raw)

        existing = await asyncio.to_thread(read)
        if existing is None:
            if required:
                raise ValueError("Historical usage tracker event is missing")
            return False
        if existing != plan["document"]:
            raise ValueError("Conflicting historical usage tracker event")
        return True

    async def write(self, plan):
        await self._validate(plan)
        await self._sql(plan, required=False)
        await self._event(plan, required=False)
        # Receipt locks and the canonical writer suppress duplicate debits and
        # usage rows. No raw SQL updates or accounting gate bypasses occur here.
        await UsageService(self.db).log_request(context=self._context(plan), **self._usage_kwargs(plan))
        await self._sql(plan, required=True)
        if not await self._event(plan, required=False):
            event = {**plan["event"], "timestamp": _time(plan["event"]["timestamp"])}
            await self.chat.write_usage_recovery(**event)
        # A lost S3 acknowledgement is safe only after exact ordinary readback.
        await self._event(plan, required=True)

    async def verify(self, plan):
        await self._validate(plan)
        result = await self._sql(plan, required=True)
        await self._event(plan, required=True)
        return {**result, "tracker_event_present": True, "tracker_consumption": "not_observed", "plan_sha256": plan["content_sha256"]}
