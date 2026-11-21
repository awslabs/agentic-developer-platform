"""Real SQL receipts and Redis reconciliation, with synthetic protected evidence."""

import hashlib
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pricing_policy import RoutingEvidence, build_pricing_decision, load_snapshot, normalize_usage
from src.agentauth import chat_project_accounting_recovery as recovery
from src.budget.project_budget import project_target
from src.budget.reservations import ReservationStore, ReservationTarget
from src.budget.settlement import settle_usage
from src.products.models import ProjectRun
from src.shared.models.audit import AuditLog
from src.shared.models.budget import BudgetSettlementReceipt, BudgetUsage
from src.shared.models.metering import MeteringAttempt, MeteringLegacyAdmission, MeteringScopeAlias, MeteringScopeGate
from src.shared.models.usage import UsageLog

RUN, OP = "run-chat", "turn-1"
REQUEST = "chat-" + hashlib.sha256(f"{RUN}\0{OP}".encode()).hexdigest()
STAMP = datetime(2026, 11, 21, 11, 0, tzinfo=UTC)


class Evidence:
    def __init__(self, source):
        self.source = source

    def read(self, *_):
        return deepcopy(self.source)


@pytest.fixture
async def state():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        for model in (
            BudgetSettlementReceipt,
            BudgetUsage,
            UsageLog,
            ProjectRun,
            AuditLog,
            MeteringAttempt,
            MeteringLegacyAdmission,
            MeteringScopeGate,
            MeteringScopeAlias,
        ):
            await conn.run_sync(lambda sync, model=model: model.__table__.create(sync))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    snapshot = load_snapshot()
    decision = build_pricing_decision(
        request_id=REQUEST,
        org_id="tenant",
        usage=normalize_usage(
            {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}, api_format="anthropic"
        ),
        evidence=RoutingEvidence(
            original_model_id="global.anthropic.claude-sonnet-5",
            billing_model_id="anthropic.claude-sonnet-5",
            served_service_tier_raw="standard",
            geography="global_cris",
            endpoint_region="us-east-1",
        ),
        rows=snapshot.rates,
        snapshot=snapshot,
        generation_id=1,
        pointer_revision=1,
    ).to_dict()
    assert decision["confidence"] == "verified"
    cost = Decimal(decision["ledger_cost_usd"])
    target = project_target("tenant", "project")
    entities = [("user", "owner"), ("org", "tenant"), ("team", "team"), ("department", "dept"), ("project", "project")]
    targets = [asdict(target)]
    for kind, identity in entities[:-1]:
        for period, start in (("daily", "2026-11-21"), ("weekly", "2026-11-16"), ("monthly", "2026-11-01")):
            targets.append(asdict(ReservationTarget("tenant", kind, identity, period, start, Decimal(10))))
    launch = dict(
        run_id=RUN,
        tenant_id="tenant",
        user_id="owner",
        team_id="team",
        session_id="session",
        sandbox_uid="pod",
        image_digest="sha256:" + "a" * 64,
        attempt=1,
        credential_epoch=1,
        lease_generation=1,
        grant_id="grant",
        grant_epoch=1,
        operations=["model.invoke"],
        expires_at=1900000000,
    )
    binding = {k: launch[k] for k in ("run_id", "tenant_id", "session_id", "image_digest", "attempt", "credential_epoch", "lease_generation")}
    binding["pod_uid"] = "pod"
    source = dict(
        launch=launch,
        teardown=dict(binding=binding, exited_at=1800000000, removed_at=1800000001),
        terminal=dict(
            terminal=dict(
                run_id=RUN,
                session_id="session",
                sandbox_uid="pod",
                lease_generation=1,
                attempt=1,
                outcome="completed",
                terminal=True,
                accounting_status="settled",
                retryable=False,
                automatic_replay_permitted=False,
                finalized_at=1800000002,
            ),
            delivery={k: launch[k] for k in ("tenant_id", "user_id", "team_id", "session_id", "run_id")},
        ),
        operation=dict(
            run_id=RUN,
            session_id="session",
            sandbox_uid="pod",
            lease_generation=1,
            operation_id=OP,
            status="confirmed",
            handoff="confirmed",
            usage_logged=True,
            reservation_status="settled",
            automatic_replay_permitted=False,
            provider_request_id="provider-receipt",
            model_id="global.anthropic.claude-sonnet-5",
            pricing_decision=decision,
            usage=dict(input_tokens=1000, output_tokens=100, estimated_usd=str(cost)),
            reservation_targets=targets,
        ),
    )
    async with sessions() as db, db.begin():
        db.add(ProjectRun(tenant_id="tenant", run_id=RUN, project_id="project", product_id="product", owner_user_id="owner", relationship_revision=1))
        db.add(
            UsageLog(
                org_id="tenant",
                request_id=REQUEST,
                timestamp=STAMP,
                department_id="dept",
                team_id="team",
                user_id="owner",
                account_type="human",
                model="global.anthropic.claude-sonnet-5",
                input_tokens=1000,
                output_tokens=100,
                cost_usd=cost,
                latency_ms=1,
                status_code=200,
                agent_run_id=RUN,
                product_id="product",
                project_id="project",
                pricing_decision=decision,
                provider_request_id="provider-receipt",
            )
        )
        await settle_usage(db, org_id="tenant", request_id=REQUEST, user_id="owner", cost=cost, total_tokens=1100, entities=entities, timestamp=STAMP)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    meter = ReservationStore(redis_url="redis://unused", ttl_seconds=3600, client=redis)
    meter._get_client = AsyncMock(return_value=redis)
    await meter.initialize_project_meter(target, Decimal(0))
    assert (await meter.reserve(REQUEST, Decimal("1"), [target])).admitted
    # An unrelated unresolved request must remain fail-closed after repair.
    assert (await meter.reserve("unknown-other", Decimal("1"), [target])).admitted
    yield sessions, Evidence(source), meter, target, cost
    await redis.aclose()
    await engine.dispose()


async def call(state, **kwargs):
    sessions, evidence, meter, *_ = state
    return await recovery.reconcile_chat_project_receipt(
        sessions,
        evidence,
        meter,
        tenant_id="tenant",
        run_id=RUN,
        operation_id=OP,
        actor_id="operator",
        reason="Repair verified original Project scope",
        **kwargs,
    )


async def counters(sessions):
    async with sessions() as db:
        return sorted(
            (r.entity_type, r.entity_id, r.period_type, str(r.total_cost_usd), r.total_tokens, r.request_count)
            for r in await db.scalars(select(BudgetUsage))
        )


async def test_preview_apply_and_replay_never_duplicate_debit_or_release_unrelated(state):
    before = await counters(state[0])
    preview = await call(state)
    async with state[0]() as db:
        assert not (await db.scalars(select(AuditLog))).all()
        assert not (await db.get(BudgetSettlementReceipt, ("tenant", REQUEST))).reservation_scope_keys
    result = await call(state, apply=True, expected_snapshot=preview["snapshot"])
    assert result["status"] == "complete" and result["new_debit"] is False
    assert await call(state, apply=True, expected_snapshot=preview["snapshot"]) == result
    assert await counters(state[0]) == before
    async with state[0]() as db:
        assert len((await db.scalars(select(AuditLog))).all()) == 1
    client = await state[2]._get_client()
    assert await client.hexists(state[3].key(), "retained:unknown-other")
    assert not await client.hexists(state[3].key(), "retained:" + REQUEST)


@pytest.mark.parametrize("mutation", ["price", "project", "tenant", "stopped", "provider", "scope", "day", "allocation", "tokens", "receipt_missing"])
async def test_conflicting_evidence_is_refused_without_mutation(state, mutation):
    sessions, evidence, _, _, _ = state
    op = evidence.source["operation"]
    if mutation == "price":
        op["pricing_decision"]["ledger_cost_usd"] = "0.000001"
    elif mutation == "tenant":
        evidence.source["launch"]["tenant_id"] = "other"
    elif mutation == "stopped":
        evidence.source["teardown"].pop("removed_at")
    elif mutation == "provider":
        op["provider_request_id"] = "other"
    elif mutation == "scope":
        op["reservation_targets"][0]["entity_id"] = "other"
    elif mutation == "day":
        op["reservation_targets"][1]["period_start"] = "2026-11-20"
    else:
        async with sessions() as db, db.begin():
            receipt = await db.get(BudgetSettlementReceipt, ("tenant", REQUEST))
            if mutation == "receipt_missing":
                await db.delete(receipt)
            elif mutation == "allocation":
                receipt.allocation_key = "wrong"
            elif mutation == "tokens":
                receipt.total_tokens += 1
            elif mutation == "project":
                (await db.get(ProjectRun, ("tenant", RUN))).project_id = "other"
    before = await counters(sessions)
    with pytest.raises(ValueError):
        await call(state)
    assert await counters(sessions) == before
    async with sessions() as db:
        assert not (await db.scalars(select(AuditLog))).all()


async def test_stale_snapshot_and_active_gate_refuse_apply(state, monkeypatch):
    preview = await call(state)
    with pytest.raises(ValueError, match="stale"):
        await call(state, apply=True, expected_snapshot="wrong")
    gate = AsyncMock(side_effect=ValueError("active metering gate"))
    monkeypatch.setattr(recovery, "lock_legacy_metering_gates", gate)
    with pytest.raises(ValueError, match="active metering gate"):
        await call(state, apply=True, expected_snapshot=preview["snapshot"])
    async with state[0]() as db:
        assert not (await db.scalars(select(AuditLog))).all()
        assert not (await db.get(BudgetSettlementReceipt, ("tenant", REQUEST))).reservation_scope_keys


async def test_interrupted_redis_release_resumes_same_committed_audit(state, monkeypatch):
    preview = await call(state)
    before = await counters(state[0])
    original = state[2].release_project_receipt
    monkeypatch.setattr(state[2], "release_project_receipt", AsyncMock(side_effect=RuntimeError("redis unavailable")))
    with pytest.raises(RuntimeError):
        await call(state, apply=True, expected_snapshot=preview["snapshot"])
    async with state[0]() as db:
        assert len((await db.scalars(select(AuditLog))).all()) == 1
        assert (await db.get(BudgetSettlementReceipt, ("tenant", REQUEST))).reservation_scope_keys == [state[3].key()]
    monkeypatch.setattr(state[2], "release_project_receipt", original)
    assert (await call(state, apply=True, expected_snapshot=preview["snapshot"]))["status"] == "complete"
    assert await counters(state[0]) == before


async def test_native_admission_requires_native_recovery(state):
    async with state[0]() as db, db.begin():
        db.add(MeteringLegacyAdmission(tenant_id="tenant", request_id=REQUEST, authenticated_tenant_id="tenant", owner_id="owner"))
    with pytest.raises(ValueError, match="own recovery path"):
        await call(state)


async def test_active_gate_is_visible_in_readonly_preview(state):
    async with state[0]() as db, db.begin():
        db.add(MeteringScopeGate(scope_key="tenant:tenant", scope_kind="tenant", tenant_id="tenant", activation="active"))
    with pytest.raises(ValueError, match="Active metering gate"):
        await call(state)


async def test_changed_authority_during_apply_rolls_back(state, monkeypatch):
    preview = await call(state)
    source = state[1].source
    calls = 0

    def changing(*_):
        nonlocal calls
        calls += 1
        result = deepcopy(source)
        if calls > 1:
            result["operation"]["provider_request_id"] = "changed"
        return result

    monkeypatch.setattr(state[1], "read", changing)
    with pytest.raises(ValueError, match="changed during recovery"):
        await call(state, apply=True, expected_snapshot=preview["snapshot"])
    async with state[0]() as db:
        assert not (await db.scalars(select(AuditLog))).all()
        assert not (await db.get(BudgetSettlementReceipt, ("tenant", REQUEST))).reservation_scope_keys


async def test_audit_cannot_be_reused_after_source_changes(state):
    preview = await call(state)
    await call(state, apply=True, expected_snapshot=preview["snapshot"])
    state[1].source["launch"]["expires_at"] += 1
    with pytest.raises(ValueError, match="evidence changed"):
        await call(state, apply=True, expected_snapshot=preview["snapshot"])
