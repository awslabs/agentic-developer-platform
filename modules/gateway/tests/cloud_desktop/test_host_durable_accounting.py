"""Verified Dev Box owners retain their identity through activated Responses billing."""

import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import psycopg2
import pytest
from sqlalchemy import insert, select

from src.budget.metering_admission import MeteringAdmissionError
from src.budget.metering_settlement import settle_metering_receipt
from src.proxy.bedrock_enforcement import RoutingDecision
from src.proxy.bedrock_routing import BedrockTarget
from src.proxy.mantle_service import MantlePassthroughService, MantleUpstreamError, drain_usage_finalizers
from src.shared.models.base import Base
from src.shared.models.budget import BudgetConfig, BudgetSettlementReceipt, BudgetUsage
from src.shared.models.metering import MeteringAttempt, MeteringAttemptScope
from src.shared.models.usage import UsageLog
from src.shared.models.vault import UserIdentity
from src.usage.metering_journal import MeteringObjectReceipt
from tests.budget import test_metering_scope_admission as scope_fixtures
from tests.budget.test_metering_person_scopes import activate_person_scopes
from tests.cloud_desktop.test_host_model_accounting import ACTOR, request
from tests.proxy.test_mantle_metering_admission import MODEL, USAGE, MockMeteredTransport, quote
from tests.proxy.test_mantle_route import StubAuth

pytest_plugins = ("tests.cloud_desktop.test_host_model_accounting", "tests.migrations.conftest_postgres")


@pytest.fixture
def journal():
    yield from scope_fixtures.journal.__wrapped__()


@pytest.fixture
async def metered(accounting, pg_head_url, journal, monkeypatch):
    admission, engine = scope_fixtures.admission_for(pg_head_url, journal)
    factory = admission._session_factory
    # Move the real enrolled host fixture into the migrated PostgreSQL database.
    # Both early host proof and the durable money path now use the same database.
    names = {
        "organizations",
        "users",
        "tenant_memberships",
        "user_identities",
        "crew_executors",
        "crew_owner_generations",
        "crew_checkpoints",
        "budget_configs",
    }
    async with accounting.factory() as original, factory() as db:
        for table in Base.metadata.sorted_tables:
            if table.name in names or table.name.startswith("dev_box"):
                rows = (await original.execute(select(table))).mappings().all()
                if rows:
                    await db.execute(insert(table), [dict(row) for row in rows])
        db.add(UserIdentity(user_id="alice", org_id="one", team_id="", provider="github", provider_user_id="123", verification_method="oauth"))
        await db.commit()
    accounting.factory = factory
    monkeypatch.setattr(accounting.service, "_get_session", lambda **_: factory())
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: factory)
    # Only the external destination choice is stubbed. Host/owner, budget,
    # durable admission/arm, journal, price and settlement all execute normally.
    monkeypatch.setattr(
        "src.proxy.mantle_service.resolve_routing_decision",
        AsyncMock(return_value=RoutingDecision(target=BedrockTarget(account_id=None, rung="platform"))),
    )
    activate_person_scopes(pg_head_url, workers=[("one", ACTOR)], roots=[("one", "alice")], anchors=["github:123"])
    calls = []

    async def provider(outgoing):
        calls.append(outgoing)
        response = {"id": "offline-provider-response", "usage": USAGE, "service_tier": "standard"}
        if json.loads(outgoing.content).get("stream"):
            event = {"type": "response.completed", "response": response}
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"event: response.completed\ndata: " + json.dumps(event).encode() + b"\n\n",
            )
        return httpx.Response(200, json=response)

    client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    mantle = MantlePassthroughService(
        StubAuth(), "https://bedrock-mantle.us-east-1.api.aws", metering=admission, metered_transport=MockMeteredTransport(), http_client=client
    )

    async def dispatch(identity, request_id, body, stream):
        identity._policy_quote = replace(quote(body), total_usd=Decimal("0.006"))
        try:
            response = await mantle.create_response(body, identity, stream=stream, model=MODEL, request_id=request_id, agent_run_id=accounting.run_id)
            if stream:
                payload = b"".join([chunk async for chunk in response])
                assert b"response.completed" in payload
                return 200
            return response.status_code
        except MantleUpstreamError as exc:
            return exc.status_code

    yield SimpleNamespace(
        accounting=accounting, factory=factory, admission=admission, journal=journal, dispatch=dispatch, calls=calls, pg_url=pg_head_url
    )
    assert await drain_usage_finalizers(timeout_seconds=10) == 0
    await client.aclose()
    await engine.dispose()


@pytest.mark.parametrize("suffix", ["responses", "responses-stream"])
async def test_activated_host_responses_settle_owner_and_run_once(metered, suffix):
    result = await request(metered.accounting, suffix=suffix, metered=True, provider_call=metered.dispatch)
    assert result.status == 200 and len(metered.calls) == 1
    assert await drain_usage_finalizers(timeout_seconds=10) == 0
    assert (result.identity.org_id, result.identity.user_id) == ("__platform__", ACTOR)
    assert await metered.accounting.redis.keys("*") == []  # SQL owns this cohort's hold.
    async with metered.factory() as db:
        attempt = (await db.scalars(select(MeteringAttempt))).one()
        receipt = (await db.scalars(select(BudgetSettlementReceipt))).one()
        usage = (await db.scalars(select(UsageLog))).one()
        rows = (await db.scalars(select(BudgetUsage))).all()
        scopes = (await db.scalars(select(MeteringAttemptScope))).all()
    assert attempt.state == "settled" and attempt.admission_version and attempt.final_version
    assert attempt.tenant_id == receipt.org_id == usage.org_id == "one"
    assert attempt.owner_id == receipt.user_id == usage.user_id == ACTOR
    assert attempt.attribution_snapshot["root_user_id"] == usage.root_human_id == "alice"
    assert attempt.attribution_snapshot["host_run_id"] == usage.agent_run_id == metered.accounting.run_id
    assert receipt.cost_usd == usage.cost_usd > 0
    assert len(scopes) == 5 and all(scope.tenant_id == "one" for scope in scopes)
    assert {(row.org_id, row.entity_type, row.entity_id) for row in rows} == {
        ("one", "root_user", "alice"),
        ("one", "user", ACTOR),
        ("one", "agent", ACTOR),
        ("one", "org", "one"),
    }
    assert len(rows) == 12 and all(row.total_cost_usd == receipt.cost_usd and row.request_count == 1 for row in rows)
    # Redelivery uses the captured owner/run after the original HTTP context is gone.
    refs = {
        kind: MeteringObjectReceipt(
            tenant_id=attempt.tenant_id,
            request_id=attempt.request_id,
            owner_id=attempt.owner_id,
            key=getattr(attempt, f"{kind}_key"),
            version_id=getattr(attempt, f"{kind}_version"),
            sha256=getattr(attempt, f"{kind}_sha256"),
        )
        for kind in ("admission", "final")
    }
    assert (
        await settle_metering_receipt(
            metered.factory,
            metered.journal,
            receipt=refs["final"],
            admission=refs["admission"],
            scope_keys=tuple(sorted(attempt.attribution_snapshot["scopes"])),
        )
        is False
    )
    async with metered.factory() as db:
        assert all(row.request_count == 1 for row in await db.scalars(select(BudgetUsage)))


@pytest.mark.parametrize("suffix", ["responses", "responses-stream"])
async def test_activated_owner_hold_refuses_second_dispatch(metered, suffix):
    async with metered.factory() as db:
        (await db.scalars(select(BudgetConfig))).one().budget_amount_usd = Decimal("0.01")
        await db.commit()

    async def reserve_only(identity, request_id, body, _stream):
        identity._policy_quote = replace(quote(body), total_usd=Decimal("0.006"))
        await metered.admission.prepare(
            context=identity, request_id=request_id, model=MODEL, original=body, submitted=body, deadline=asyncio.get_running_loop().time() + 30
        )
        return 200

    held = await request(metered.accounting, suffix=suffix, metered=True, provider_call=reserve_only)
    assert held.status == 200 and not metered.calls
    refused = await request(metered.accounting, suffix=suffix, metered=True, provider_call=metered.dispatch)
    assert refused.status == 402 and not metered.calls
    async with metered.factory() as db:
        attempt = (await db.scalars(select(MeteringAttempt))).one()
        assert attempt.state == "prepared" and attempt.tenant_id == "one"
        assert (await db.scalars(select(BudgetSettlementReceipt))).all() == []
        assert (await db.scalars(select(UsageLog))).all() == []


@pytest.mark.parametrize("corruption", ["missing_binding", "tenant", "root", "host_run", "instance", "role", "non_host"])
async def test_durable_admission_cannot_adopt_unverified_host_attribution(metered, corruption):
    async def corrupt_then_prepare(identity, request_id, body, _stream):
        if corruption == "missing_binding":
            identity._protected_run_binding = None
        elif corruption == "tenant":
            object.__setattr__(identity, "attributed_org_id", "two")
        elif corruption == "root":
            object.__setattr__(identity, "attributed_user_id", "bob")
        elif corruption == "host_run":
            identity._dev_box_host_run_id = "foreign"
        elif corruption == "instance":
            identity._dev_box_instance_id = None
        elif corruption == "role":
            identity._dev_box_role_arn = None
        elif corruption == "non_host":
            identity.requires_host_identity = False
        with pytest.raises(MeteringAdmissionError):
            await metered.admission.prepare(
                context=identity, request_id=request_id, model=MODEL, original=body, submitted=body, deadline=asyncio.get_running_loop().time() + 30
            )
        return 403

    result = await request(metered.accounting, suffix="responses", metered=True, provider_call=corrupt_then_prepare)
    assert result.status == 403 and not metered.calls
    async with metered.factory() as db:
        assert (await db.scalars(select(MeteringAttempt))).all() == []


async def test_changed_host_run_snapshot_cannot_arm(metered):
    async def changed_snapshot(identity, request_id, body, _stream):
        identity._policy_quote = quote(body)
        attempt = await metered.admission.prepare(
            context=identity, request_id=request_id, model=MODEL, original=body, submitted=body, deadline=asyncio.get_running_loop().time() + 30
        )
        with psycopg2.connect(metered.pg_url) as connection, connection.cursor() as cursor:
            cursor.execute(
                "UPDATE metering_attempts SET attribution_snapshot=jsonb_set(attribution_snapshot::jsonb, '{host_run_id}', '\"foreign\"'::jsonb) "
                "WHERE request_id=%s",
                (request_id,),
            )
        with pytest.raises(MeteringAdmissionError, match="cannot be armed"):
            await metered.admission.arm(
                attempt, submitted=body, model=MODEL, destination="https://bedrock-mantle.us-east-1.api.aws/openai/v1/responses"
            )
        return 403

    assert (await request(metered.accounting, suffix="responses", metered=True, provider_call=changed_snapshot)).status == 403
    assert not metered.calls


@pytest.mark.parametrize("scope_kind", ["root_user", "person"])
async def test_verified_host_does_not_bypass_durable_scope_activation(metered, scope_kind):
    with psycopg2.connect(metered.pg_url) as connection, connection.cursor() as cursor:
        cursor.execute("UPDATE metering_scope_gates SET readiness='unready' WHERE scope_kind=%s", (scope_kind,))
    result = await request(metered.accounting, suffix="responses", metered=True, provider_call=metered.dispatch)
    assert result.status == 503 and not metered.calls
    async with metered.factory() as db:
        assert (await db.scalars(select(MeteringAttempt))).all() == []
