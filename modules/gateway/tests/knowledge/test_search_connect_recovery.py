"""Recovery refuses uncertain/contradictory evidence; exact retry is harmless."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import fakeredis.aioredis
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.budget.enforcement_settings import BudgetAccountingGap
from src.budget.project_budget import project_target
from src.budget.reservations import ReservationStore
from src.knowledge import search_connect_recovery as recovery
from src.products.models import ProjectRun
from src.shared.models.audit import AuditLog
from src.shared.models.budget import BudgetSettlementReceipt
from src.shared.models.metering import MeteringAttempt, MeteringLegacyAdmission, MeteringScopeAlias, MeteringScopeGate
from src.shared.models.usage import UsageLog

RID = "search-request"


@pytest.fixture
async def state():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        for model in (
            BudgetAccountingGap,
            ProjectRun,
            AuditLog,
            BudgetSettlementReceipt,
            MeteringAttempt,
            MeteringLegacyAdmission,
            MeteringScopeAlias,
            MeteringScopeGate,
            UsageLog,
        ):
            await conn.run_sync(lambda c, m=model: m.__table__.create(c))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db, db.begin():
        db.add(
            ProjectRun(tenant_id="tenant", run_id="run", project_id="project", product_id="product", owner_user_id="owner", relationship_revision=1)
        )
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = ReservationStore("redis://test", 120, client=redis)
    target = project_target("tenant", "project")
    fields = {"": "0.000164:1000000000000", "pending:": "0:1795308705", "retained:": "0:1000000000000", "bounded:": None, "unbounded:": None}
    await redis.hset(
        target.key(),
        mapping={
            "__initialized__": "0:1000000000000000",
            "__settled__": "2.25:1000000000000000",
            **{p + RID: v for p, v in fields.items() if v is not None},
            "retained:sibling": "0:1000000000000",
            "pending:sibling": "0:1",
            "sibling": "0.4:1000000000000",
        },
    )
    launch = {
        "run_id": "run",
        "tenant_id": "tenant",
        "user_id": "owner",
        "team_id": "team",
        "session_id": "session",
        "sandbox_uid": "pod",
        "image_digest": "sha256:" + 64 * "a",
        "attempt": 1,
        "lease_generation": 1,
    }
    source = {
        "launch": launch,
        "teardown": {
            "exited_at": 1795308800,
            "removed_at": 1795308801,
            "binding": {
                **{k: launch[k] for k in ("run_id", "tenant_id", "session_id", "image_digest", "attempt", "lease_generation")},
                "pod_uid": "pod",
            },
        },
        "terminal": {"terminal": {"run_id": "run", "terminal": True}},
    }
    receipt = {
        "request_id": RID,
        "receipt_id": RID,
        "tenant_id": "tenant",
        "user_id": "owner",
        "team_id": "team",
        "tool_name": "knowledge___search",
        "channel": "tool",
        "arrived_at": "2026-11-22T00:51:15.315Z",
        "estimated_cost_usd": Decimal("0.000164"),
        "accounting_status": "pending",
    }
    activity = Mock(read=Mock(return_value=receipt))
    records = [
        {"request_id": "gateway-request", "event": "request_start", "path": "/v1/chat/data/tools/call", "timestamp": "2026-11-22T00:51:14Z"},
        {"request_id": "gateway-request", "BudgetReservationOutcome": 1, "outcome": "reserved", "_aws": {"Timestamp": 1795308675315}},
        {
            "request_id": "gateway-request",
            "message": "Knowledge content search unavailable",
            "exc_info": "in forward_door\nin _connect\nin connect_tcp\nasyncio.exceptions.CancelledError\nraise TimeoutError from exc_val",
        },
        {
            "request_id": "gateway-request",
            "event": "request_end",
            "path": "/v1/chat/data/tools/call",
            "status_code": 503,
            "timestamp": "2026-11-22T00:51:45Z",
        },
    ]
    request = {
        "tenant_id": "tenant",
        "request_id": RID,
        "gateway_request_id": "gateway-request",
        "run_id": "run",
        "project_id": "project",
        "original_fields": fields,
        "reason": "Operator verified original pre-send connection failure",
    }
    s = SimpleNamespace(
        sessions=sessions, store=store, activity=activity, request=request, records=records, source=source, redis=redis, target=target
    )
    yield s
    await store.close()
    await engine.dispose()


async def call(s, **kwargs):
    return await recovery.recover(
        s.sessions, s.store, s.activity, request=s.request, records=s.records, source=s.source, actor_id="operator", **kwargs
    )


async def test_preview_apply_retry_preserves_settled_spend_and_sibling(state):
    s = state
    before = await s.redis.hgetall(s.target.key())
    plan = await call(s)
    assert await s.redis.hgetall(s.target.key()) == before
    async with s.sessions() as db:
        assert await db.scalar(select(AuditLog)) is None
    result = await call(s, apply=True, expected_snapshot=plan["snapshot"])
    assert result["status"] == "complete"
    assert await s.redis.hget(s.target.key(), "__settled__") == "2.25:1000000000000000"
    assert await s.redis.hget(s.target.key(), "pending:sibling") == "0:1"
    assert await s.redis.get(s.target.key() + ":settled:" + RID) == "0"
    assert await s.store.snapshot(s.target) is None  # sibling still blocks
    assert await call(s, apply=True, expected_snapshot=plan["snapshot"]) == result
    async with s.sessions() as db:
        assert len((await db.scalars(select(AuditLog))).all()) == 1
        assert await db.scalar(select(BudgetSettlementReceipt)) is None
    assert s.activity.record_tool_accounting.call_args.kwargs["status"] == "not_started"


@pytest.mark.parametrize(
    "change", ["trace", "correlation", "actor", "scope", "hold", "native_gate", "native_admission", "gap", "usage", "teardown", "snapshot"]
)
async def test_refuses_changed_or_unsupported_evidence(state, change):
    s = state
    plan = await call(s)
    if change == "trace":
        s.records[2]["exc_info"] = "ReadTimeout"
    elif change == "correlation":
        s.records[1]["_aws"]["Timestamp"] += 1000
    elif change == "actor":
        s.activity.read.return_value["user_id"] = "other"
    elif change == "scope":
        s.request["project_id"] = "other"
    elif change == "hold":
        await s.redis.hset(s.target.key(), RID, "0.01:1000000000000")
    elif change == "teardown":
        s.source["teardown"]["binding"]["pod_uid"] = "other"
    elif change == "snapshot":
        s.request["reason"] = "different"
    else:
        async with s.sessions() as db, db.begin():
            if change == "native_gate":
                db.add(MeteringScopeGate(scope_key="tenant:tenant", scope_kind="tenant", tenant_id="tenant", activation="active"))
            elif change == "native_admission":
                db.add(MeteringLegacyAdmission(tenant_id="tenant", request_id=RID, authenticated_tenant_id="tenant", owner_id="owner"))
            elif change == "gap":
                db.add(BudgetAccountingGap(request_id=RID, scope_key="global"))
            else:
                db.add(
                    BudgetSettlementReceipt(
                        org_id="tenant",
                        request_id=RID,
                        user_id="owner",
                        cost_usd=Decimal("0.01"),
                        total_tokens=1,
                        allocation_key="allocation",
                        reservation_scope_keys=[],
                    )
                )
    before = await s.redis.hgetall(s.target.key())
    with pytest.raises(ValueError):
        await call(s, apply=True, expected_snapshot=plan["snapshot"])
    assert await s.redis.hgetall(s.target.key()) == before
    s.activity.record_tool_accounting.assert_not_called()


async def test_interrupted_activity_update_resumes_original_audit(state):
    s = state
    plan = await call(s)
    s.activity.record_tool_accounting.side_effect = RuntimeError("activity temporarily unavailable")
    with pytest.raises(RuntimeError):
        await call(s, apply=True, expected_snapshot=plan["snapshot"])
    assert await s.redis.get(s.target.key() + ":settled:" + RID) == "0"
    s.activity.record_tool_accounting.side_effect = None
    result = await call(s, apply=True, expected_snapshot=plan["snapshot"])
    assert result["status"] == "complete"
    assert await s.redis.hget(s.target.key(), "__settled__") == "2.25:1000000000000000"


async def test_audit_does_not_authorize_changed_evidence(state):
    plan = await call(state)
    await call(state, apply=True, expected_snapshot=plan["snapshot"])
    state.records[0]["client_ip"] = "changed"
    with pytest.raises(ValueError, match="snapshot is stale"):
        await call(state, apply=True, expected_snapshot=plan["snapshot"])
