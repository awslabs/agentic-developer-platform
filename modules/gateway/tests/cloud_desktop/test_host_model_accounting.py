"""An enrolled host must debit its verified owner before a paid dispatch."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import fakeredis.aioredis
import pytest
from sqlalchemy import select

from pricing_policy import RoutingEvidence, build_pricing_decision, load_snapshot, normalize_usage
from src.agentauth.model_identity import AgentModelIdentityMiddleware
from src.budget.config import BudgetConfig as EnforcementConfig
from src.budget.enforcement_middleware import BudgetEnforcementMiddleware
from src.budget.enforcement_service import BudgetEnforcementService
from src.budget.reservations import ReservationStore
from src.budget.run_binding import RunBinding
from src.shared.models.base import Base
from src.shared.models.budget import BudgetConfig, BudgetSettlementReceipt, BudgetUsage
from src.shared.models.dev_box import DevBox, DevBoxAccessSession
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import User
from src.shared.models.usage import UsageLog
from src.shared.schemas.auth import TokenContext
from src.usage.service import UsageService

pytest_plugins = ("tests.cloud_desktop.test_host_enrollment",)
MODEL = "anthropic.claude-sonnet-5"
BODY = json.dumps({"max_tokens": 32000, "messages": [{"role": "user", "content": "hello"}]}).encode()
ACTOR = "iam-agent:dev-box-guest"
CALLER = "arn:aws:sts::000000000000:assumed-role/guest/i-0123456789abcdef0"


@pytest.fixture
async def accounting(active_host, monkeypatch):
    factory, run_store, run_id = active_host
    # Keep the actual enrollment/host database and add the production ledgers.
    async with factory.kw["bind"].begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: factory)
    monkeypatch.setattr(
        "src.auth.caller_provenance.get_settings",
        lambda: SimpleNamespace(trust_apigw_headers=True, apigw_provenance_secret="offline-edge-proof"),
    )
    config = EnforcementConfig()
    object.__setattr__(config, "budget_run_cap_enabled", False)
    monkeypatch.setattr("src.budget.enforcement_service.budget_config", config)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    service = BudgetEnforcementService(reservations=ReservationStore(redis_url=None, ttl_seconds=120, client=redis))
    monkeypatch.setattr(service, "_get_session", lambda **_: factory())
    async with factory() as db:
        db.add(BudgetConfig(org_id="one", entity_type="root_user", entity_id="alice", period_type="daily", budget_amount_usd=Decimal("0.50")))
        await db.commit()
    yield SimpleNamespace(factory=factory, store=run_store, run_id=run_id, service=service, redis=redis, config=config)
    await redis.aclose()


async def request(
    harness,
    *,
    suffix="invoke",
    run_id=None,
    caller=CALLER,
    provenance="offline-edge-proof",
    settle=True,
    attributed_org="__platform__",
    method="POST",
    provider_call=None,
    metered=False,
):
    identity = TokenContext(
        user_id=ACTOR,
        org_id="__platform__",
        attributed_org_id=attributed_org,
        team_id="",
        department_id="",
        account_type="service",
        auth_source="iam",
        scope="internal",
        requires_host_identity=True,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    request_id = str(uuid4())
    responses = suffix in {"responses", "responses-stream"}
    model = "openai.gpt-5.5" if responses else MODEL
    body = (
        json.dumps({"model": model, "input": "hello", "max_output_tokens": 20, "stream": suffix == "responses-stream"}).encode()
        if responses
        else BODY
    )
    selected_run = harness.run_id if run_id is None else run_id
    headers = [(b"x-caller-identity", caller.encode()), (b"x-adp-edge-provenance", provenance.encode()), (b"x-agent-orgid", b"two")]
    if selected_run:
        headers.append((b"x-agent-runid", selected_run.encode()))
    scope = {
        "type": "http",
        "method": method,
        "path": "/openai/v1/responses" if responses else f"/model/{MODEL}/{suffix}",
        "app": SimpleNamespace(state=SimpleNamespace(metered_responses_ready=metered)),
        "headers": headers,
        "state": {"token_context": identity, "request_id": request_id},
    }
    sent, dispatched, reservation_keys = [], [], []
    frames = iter([{"type": "http.request", "body": body[:7], "more_body": True}, {"type": "http.request", "body": body[7:]}])

    async def receive():
        return next(frames, {"type": "http.disconnect"})

    async def send(message):
        sent.append(message)

    async def provider(scope, receive, send):
        # This is the paid boundary: both real middleware layers ran first.
        dispatched.append((identity.attributed_org_id, identity.attributed_user_id))
        assert (identity.org_id, identity.user_id, identity.account_type) == ("__platform__", ACTOR, "service")
        chunks = []
        while True:
            frame = await receive()
            chunks.append(frame.get("body", b""))
            if not frame.get("more_body", False):
                break
        assert b"".join(chunks) == body
        identity._budget_provider_started = True
        reservation_keys.extend(await harness.redis.keys("*"))
        status = 200
        if provider_call is not None:
            status = await provider_call(identity, request_id, body, suffix == "responses-stream")
        elif settle:
            snapshot = load_snapshot()
            decision = build_pricing_decision(
                request_id=request_id,
                org_id=identity.attributed_org_id,
                usage=normalize_usage(
                    {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    api_format="openai" if responses else "anthropic",
                ),
                evidence=RoutingEvidence(
                    original_model_id=model,
                    billing_model_id=model,
                    served_service_tier_raw="standard",
                    geography="in_region",
                    endpoint_region="us-east-1",
                ),
                rows=snapshot.rates,
                snapshot=snapshot,
            )
            async with harness.factory() as db:
                await UsageService(db).log_request(
                    context=identity,
                    model=model,
                    input_tokens=10,
                    output_tokens=2,
                    cost_usd=decision.ledger_cost,
                    latency_ms=1,
                    status_code=200,
                    request_id=request_id,
                    agent_run_id=selected_run,
                    pricing_decision=decision,
                )
        await send({"type": "http.response.start", "status": status, "headers": []})
        if suffix in {"invoke-with-response-stream", "responses-stream"}:
            await send({"type": "http.response.body", "body": b"first", "more_body": True})
        await send({"type": "http.response.body", "body": b"done"})

    app = AgentModelIdentityMiddleware(BudgetEnforcementMiddleware(provider, harness.service))
    await app(scope, receive, send)
    return SimpleNamespace(
        status=next(x["status"] for x in sent if x["type"] == "http.response.start"), dispatched=dispatched, identity=identity, keys=reservation_keys
    )


@pytest.mark.parametrize("suffix", ["invoke", "invoke-with-response-stream", "responses", "responses-stream"])
@pytest.mark.parametrize("attributed_org", ["__platform__", "two"])
@pytest.mark.parametrize("run_caps", ["off", "shadow"])
async def test_verified_owner_reservation_and_actual_settlement(accounting, suffix, attributed_org, run_caps):
    object.__setattr__(accounting.config, "budget_run_cap_enabled", run_caps == "shadow")
    object.__setattr__(accounting.config, "budget_run_binding_mode", "shadow")
    result = await request(accounting, suffix=suffix, attributed_org=attributed_org)
    assert result.status == 200 and result.dispatched == [("one", "alice")]
    assert result.keys and any("root_user:alice" in key for key in result.keys)
    assert all("__platform__" not in key and ":two:" not in key for key in result.keys)
    async with accounting.factory() as db:
        receipt = (await db.scalars(select(BudgetSettlementReceipt))).one()
        usage = (await db.scalars(select(UsageLog))).one()
        rows = (await db.scalars(select(BudgetUsage))).all()
    assert receipt.org_id == usage.org_id == "one"
    assert receipt.user_id == usage.user_id == ACTOR
    assert usage.root_human_id == "alice" and usage.agent_run_id == accounting.run_id
    assert receipt.cost_usd == usage.cost_usd > 0
    assert usage.pricing_confidence == "estimated"  # Offline pricing uses the real bundled-snapshot fallback.
    assert {(row.org_id, row.entity_type, row.entity_id) for row in rows} == {
        ("one", "root_user", "alice"),
        ("one", "user", ACTOR),
        ("one", "agent", ACTOR),
        ("one", "org", "one"),
    }
    assert len(rows) == 12 and all(row.total_cost_usd == receipt.cost_usd and row.request_count == 1 for row in rows)


@pytest.mark.parametrize("suffix", ["invoke", "invoke-with-response-stream", "responses", "responses-stream"])
@pytest.mark.parametrize("exhaustion", ["settled", "inflight"])
async def test_owner_budget_refuses_before_provider(accounting, suffix, exhaustion):
    if suffix.startswith("responses"):
        async with accounting.factory() as db:
            (await db.scalars(select(BudgetConfig))).one().budget_amount_usd = Decimal("0.07")
            await db.commit()
    if exhaustion == "settled":
        async with accounting.factory() as db:
            db.add(
                BudgetUsage(
                    org_id="one",
                    entity_type="root_user",
                    entity_id="alice",
                    period_type="daily",
                    period_start=datetime.now(UTC).date(),
                    total_cost_usd=Decimal("0.50"),
                )
            )
            await db.commit()
    else:
        first = await request(accounting, suffix=suffix, settle=False)
        assert first.status == 200 and first.dispatched == [("one", "alice")]
    refused = await request(accounting, suffix=suffix)
    assert refused.status == 402 and refused.dispatched == []
    async with accounting.factory() as db:
        assert (await db.scalars(select(BudgetSettlementReceipt))).all() == []
        assert (await db.scalars(select(UsageLog))).all() == []


@pytest.mark.parametrize("run_caps", ["off", "shadow"])
@pytest.mark.parametrize(
    "failure",
    [
        "missing_run",
        "foreign_run",
        "foreign_instance",
        "foreign_role",
        "provenance",
        "generation",
        "stopped",
        "revoked",
        "expired",
        "nonhuman",
        "other_route",
        "other_method",
        "run_unavailable",
        "database_unavailable",
    ],
)
async def test_invalid_host_cannot_reserve_or_dispatch(accounting, run_caps, failure, monkeypatch):
    object.__setattr__(accounting.config, "budget_run_cap_enabled", run_caps == "shadow")
    object.__setattr__(accounting.config, "budget_run_binding_mode", "shadow")
    kwargs = {}
    if failure == "missing_run":
        kwargs["run_id"] = ""
    elif failure == "foreign_run":
        kwargs["run_id"] = "another-run"
    elif failure == "foreign_instance":
        kwargs["caller"] = CALLER.replace("i-0123456789abcdef0", "i-11111111111111111")
    elif failure == "foreign_role":
        kwargs["caller"] = CALLER.replace("/guest/", "/foreign/")
    elif failure == "provenance":
        kwargs["provenance"] = "untrusted"
    elif failure == "other_route":
        kwargs["suffix"] = "unregistered"
    elif failure == "other_method":
        kwargs["method"] = "GET"
    elif failure in {"run_unavailable", "database_unavailable"}:

        def unavailable(*_args, **_kwargs):
            raise RuntimeError("offline dependency unavailable")

        if failure == "run_unavailable":
            monkeypatch.setattr("src.proxy.bedrock_principal.read_routing_run", unavailable)
        else:
            monkeypatch.setattr("src.shared.database.get_session_factory", unavailable)
    else:
        async with accounting.factory() as db:
            box = await db.get(DevBox, "host-box")
            if failure == "generation":
                box.machine_generation += 1
            elif failure == "stopped":
                box.desired_state = "stopped"
            elif failure == "revoked":
                membership = await db.scalar(select(TenantMembership).where(TenantMembership.user_id == "alice"))
                membership.revoked_at = datetime.now(UTC)
            elif failure == "expired":
                access = await db.scalar(select(DevBoxAccessSession))
                access.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            elif failure == "nonhuman":
                (await db.get(User, "alice")).user_kind = "service"
            await db.commit()
    refused = await request(accounting, **kwargs)
    assert refused.status == (503 if failure.endswith("unavailable") else 403) and refused.dispatched == []
    assert await accounting.redis.keys("*") == []
    async with accounting.factory() as db:
        assert (await db.scalars(select(BudgetSettlementReceipt))).all() == []
        assert (await db.scalars(select(UsageLog))).all() == []


@pytest.mark.parametrize("run_caps", ["off", "shadow"])
@pytest.mark.parametrize("failure", ["missing_binding", "host_run", "asserted_run", "tenant", "owner"])
async def test_budget_refuses_unverified_host_even_without_model_middleware(monkeypatch, run_caps, failure):
    config = EnforcementConfig()
    object.__setattr__(config, "budget_run_cap_enabled", run_caps == "shadow")
    object.__setattr__(config, "budget_run_binding_mode", "shadow")
    monkeypatch.setattr("src.budget.enforcement_service.budget_config", config)
    identity = TokenContext(
        user_id=ACTOR,
        org_id="__platform__",
        team_id="",
        department_id="",
        account_type="service",
        auth_source="iam",
        requires_host_identity=True,
        expires_at=datetime.now(UTC),
    )
    identity._protected_run_binding = RunBinding(
        run_id="run", correlation_id="", tenant_id="one", user_id="alice", root_human_id="alice", is_human_rooted=True
    )
    identity._dev_box_host_run_id = "run"
    object.__setattr__(identity, "attributed_org_id", "one")
    object.__setattr__(identity, "attributed_user_id", "alice")
    if failure == "missing_binding":
        identity._protected_run_binding = None
    elif failure == "host_run":
        identity._dev_box_host_run_id = "different"
    elif failure == "tenant":
        object.__setattr__(identity, "attributed_org_id", "two")
    elif failure == "owner":
        object.__setattr__(identity, "attributed_user_id", "bob")
    result = await BudgetEnforcementService().prepare_enforcement_context(identity, "different" if failure == "asserted_run" else "run")
    assert result is not None and not result.allowed and result.scope == "run"
