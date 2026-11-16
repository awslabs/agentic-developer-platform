"""WA feature allowances isolate Products and retain real native uncertainty."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.evidence import ProviderObservation
from l5_services.models.run import Run
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.auth.dependencies import get_current_user
from src.budget.native_service_budget import policy_reference
from src.budget.well_architected_budget import entity_id, exposure, require_well_architected_budget
from src.products import well_architected_budget_routes as routes
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.budget import BudgetConfig, BudgetUsage
from src.shared.schemas.auth import TokenContext
from tests.l5.test_transform_native_budget import create_schema

NOW = datetime(2026, 11, 16, 12, tzinfo=UTC)
SCOPE = {"tenant_id": "tenant-one", "project_id": "project-one", "product_id": "product-one"}
URL = "/v1/products/product-one/projects/project-one/services/well_architected/budget/daily"


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wa-budget.db'}")
    await create_schema(engine)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def budget(db, *, scope=SCOPE, amount="10", **overrides):
    row = BudgetConfig(
        **{
            "id": str(uuid4()),
            "org_id": scope["tenant_id"],
            "entity_type": "native_service",
            "entity_id": entity_id(scope),
            "period_type": "daily",
            "enforcement_mode": "hard",
            "budget_amount_usd": Decimal(amount),
            "updated_at": NOW,
            **overrides,
        }
    )
    db.add(row)
    await db.flush()
    return row


async def admitted_run(db, *, scope=SCOPE, amount="4", admitted=NOW, service="well_architected", origin="adp_submitted"):
    configuration = await db.scalar(
        select(Configuration).where(
            Configuration.tenant_id == scope["tenant_id"],
            Configuration.product_id == scope["product_id"],
            Configuration.project_id == scope["project_id"],
            Configuration.service_id == service,
        )
    )
    if configuration is None:
        configuration = Configuration(
            **scope,
            configuration_id=str(uuid4()),
            service_id=service,
            relationship_revision="1",
            owner_id="owner-one",
            current_revision=1,
            handoff_state="linked",
        )
        db.add(configuration)
        await db.flush()
        db.add(
            ConfigurationVersion(
                tenant_id=scope["tenant_id"],
                configuration_id=configuration.configuration_id,
                revision=1,
                settings={},
                inherited_fields=[],
                gaps=[],
                state="ready",
                hash="a" * 64,
            )
        )
        await db.flush()
    row = Run(
        **scope,
        run_id=str(uuid4()),
        service_id=service,
        configuration_id=configuration.configuration_id,
        configuration_revision=1,
        binding_id="binding-one",
        trigger_id="manual",
        binding_generation=1,
        input={"service_id": service},
        admission={"admitted_at": admitted.isoformat(), "limits": {"max_cost": amount, "policy_ref": {"record_id": "deleted-legacy-policy"}}},
        origin=origin,
        state="running",
        provider_state="running",
        deadline_at=admitted + timedelta(hours=1),
    )
    db.add(row)
    await db.flush()
    return row


async def terminal(db, run, at, *, matched=True, status="COMPLETED"):
    native = {
        "tenant_id": run.tenant_id,
        "project_id": run.project_id,
        "profile_arn": "profile-one",
        "generation_id": "generation-one",
        "name": "original-generation",
    }
    run.native_job_ref, run.provider_state = native, "completed"
    db.add(
        ProviderObservation(
            tenant_id=run.tenant_id,
            observation_id=str(uuid4()),
            run_id=run.run_id,
            work_id=str(uuid4()),
            observed_at=at,
            payload={
                "outcome": "completed",
                "native_status": status,
                "native_job_ref": native if matched else {**native, "generation_id": "different"},
            },
        )
    )
    await db.flush()


def limits(row, amount="1", scope=SCOPE):
    return {"max_cost": amount, "policy_ref": policy_reference(row, scope["project_id"])}


async def test_only_selected_wa_scope_counts_without_org_budget(sessions):
    async with sessions() as db:
        row = await budget(db)
        await admitted_run(db, amount="7")
        for other in ({**SCOPE, "tenant_id": "other-tenant"}, {**SCOPE, "product_id": "other-product"}, {**SCOPE, "project_id": "other-project"}):
            await admitted_run(db, amount="900", scope=other)
        for service in ("transform", "finops", "devops"):
            await admitted_run(db, amount="900", service=service)
        await admitted_run(db, amount="900", origin="native")
        db.add(
            BudgetUsage(
                org_id=SCOPE["tenant_id"],
                entity_type="org",
                entity_id=SCOPE["tenant_id"],
                period_type="daily",
                period_start=NOW.date(),
                total_cost_usd=Decimal("9999"),
            )
        )
        await db.flush()
        assert await db.scalar(select(func.count()).select_from(BudgetConfig).where(BudgetConfig.entity_type == "org")) == 0
        value = await exposure(db, SCOPE, "daily", NOW)
        assert value["exposure_usd"] == 7 and value["current_period_admissions"] == 1
        assert value["observed_native_cost_usd"] is None and value["cost_status"] == "unknown"
        assert await require_well_architected_budget(db, limits(row, "3"), SCOPE, NOW, AsyncMock(return_value=None)) is None
        with pytest.raises(HTTPException) as error:
            await require_well_architected_budget(db, limits(row, "3.01"), SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "budget_exhausted"
        await db.delete(row)
        await db.flush()
        replacement = await budget(db, amount="7")
        with pytest.raises(HTTPException) as error:
            await require_well_architected_budget(db, limits(replacement), SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "budget_exhausted"


@pytest.mark.parametrize(
    "overrides",
    [
        {"entity_type": "org", "entity_id": "tenant-one"},
        {"entity_id": "transform"},
        {"entity_id": "finops"},
        {"entity_id": entity_id({**SCOPE, "product_id": "other-product"})},
        {"entity_id": entity_id({**SCOPE, "project_id": "other-project"})},
        {"org_id": "other-tenant"},
        {"enforcement_mode": "soft"},
        {"period_type": "run"},
    ],
)
async def test_wa_rejects_foreign_or_noncanonical_policy(sessions, overrides):
    async with sessions() as db:
        row = await budget(db, **overrides)
        selected = limits(row)
        selected["policy_ref"]["tenant_id"] = SCOPE["tenant_id"]
        with pytest.raises(HTTPException) as error:
            await require_well_architected_budget(db, selected, SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "well_architected_budget_unavailable"


@pytest.mark.parametrize(
    "field,value", [("project_id", "other-project"), ("record_revision", "stale"), ("record_type", "project"), ("source_connection_id", "foreign")]
)
async def test_exact_policy_reference_required(sessions, field, value):
    async with sessions() as db:
        selected = limits(await budget(db))
        selected["policy_ref"][field] = value
        with pytest.raises(HTTPException):
            await require_well_architected_budget(db, selected, SCOPE, NOW, AsyncMock(return_value=None))


async def test_terminal_identity_proof_and_unknown_carryover_survive_period_rollover(sessions):
    previous = NOW - timedelta(days=1)
    async with sessions() as db:
        old = await admitted_run(db, amount="2", admitted=previous)
        await terminal(db, old, previous + timedelta(minutes=1))
        await terminal(db, old, NOW)  # Repeated collection cannot alter original terminal date.
        expired = await admitted_run(db, amount="3", admitted=previous)
        expired.state = "expired"
        wrong = await admitted_run(db, amount="5", admitted=previous)
        await terminal(db, wrong, previous + timedelta(minutes=1), matched=False)
        local = await admitted_run(db, amount="6", admitted=previous)
        await terminal(db, local, previous + timedelta(minutes=1), status=None)
        await admitted_run(db, amount="4")
        value = await exposure(db, SCOPE, "daily", NOW)
        assert value["committed_allowance_usd"] == 4
        assert value["retained_allowance_usd"] == 14
        assert value["historical_terminal_allowance_usd"] == 2
        assert (await exposure(db, SCOPE, "daily", NOW + timedelta(days=1)))["retained_allowance_usd"] == 18
        assert old.admission["limits"]["max_cost"] == "2"


async def test_replay_reuses_original_reservation_after_policy_deletion(sessions):
    async with sessions() as db:
        row = await budget(db, amount="1")
        selected = limits(row)
        original = await admitted_run(db, amount="1")
        await db.delete(row)
        await db.flush()
        assert await require_well_architected_budget(db, selected, SCOPE, NOW, AsyncMock(return_value=original)) is original
        assert (await exposure(db, SCOPE, "daily", NOW))["exposure_usd"] == 1
        assert await db.scalar(select(func.count()).select_from(Run)) == 1


async def test_monthly_reference_cannot_bypass_daily_cap(sessions):
    async with sessions() as db:
        await budget(db, amount="1")
        monthly = await budget(db, amount="100", period_type="monthly")
        with pytest.raises(HTTPException) as error:
            await require_well_architected_budget(db, limits(monthly, "2"), SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "budget_exhausted" and error.value.detail["period_type"] == "daily"


@pytest.mark.parametrize("amount", ["NaN", "Infinity", "-1", "0", "invalid"])
async def test_malformed_retained_reservation_fails_closed(sessions, amount):
    async with sessions() as db:
        row = await budget(db)
        await admitted_run(db, amount=amount)
        with pytest.raises(HTTPException) as error:
            await require_well_architected_budget(db, limits(row), SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "well_architected_budget_unavailable"


@pytest.fixture
async def api(sessions, monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    actor = TokenContext(
        user_id="owner-one", org_id="tenant-one", team_id="", department_id="", account_type="human", expires_at=NOW + timedelta(days=1000)
    )
    access = AsyncMock(return_value=(SimpleNamespace(id="product-one"), None, True, True))
    monkeypatch.setattr(routes, "accessible_project", access)
    app.dependency_overrides[get_current_user] = lambda: actor

    async def session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, actor, access


async def test_api_scopes_policy_and_preserves_preconditions_accounting_and_audit(api, sessions):
    client, _, access = api
    async with sessions() as db:
        await admitted_run(db, amount="7", admitted=datetime.now(UTC) - timedelta(minutes=1))
        await db.commit()
    absent = await client.get(URL)
    assert absent.json()["policy_ref"] is None and absent.json()["exposure_usd"] == 7
    body = {"budget_amount_usd": "7", "reason": "Only this Product's architecture review"}
    assert (await client.put(URL, json=body)).status_code == 428
    refused = await client.put(URL, json={**body, "budget_amount_usd": "6.99"}, headers={"If-None-Match": "*"})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "well_architected_budget_below_exposure"
    created = await client.put(URL, json=body, headers={"If-None-Match": "*"})
    assert created.status_code == 200, created.text
    value = created.json()
    assert value["entity_id"] == entity_id(SCOPE) and value["remaining_allowance_usd"] == 0
    assert value["scope"] == "product_project_native_service" and value["observed_native_cost_usd"] is None
    assert created.headers["cache-control"] == "no-store"
    assert access.call_args.kwargs == {"write": True}
    assert (await client.put(URL, json=body, headers={"If-None-Match": "*"})).status_code == 412
    changed = await client.put(URL, json={**body, "budget_amount_usd": "8"}, headers={"If-Match": created.headers["etag"]})
    assert changed.status_code == 200 and changed.headers["etag"] != created.headers["etag"]
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(BudgetConfig)) == 1
        assert await db.scalar(select(func.count()).select_from(AuditLog)) == 2
        with pytest.raises(HTTPException):
            await require_well_architected_budget(
                db, {"max_cost": "1", "policy_ref": value["policy_ref"]}, SCOPE, datetime.now(UTC), AsyncMock(return_value=None)
            )


async def test_api_cannot_widen_scope_or_disable_cap_and_requires_product_authority(api):
    client, actor, access = api
    body = {"budget_amount_usd": "10", "reason": "Bound native allowance"}
    for extra in ({"entity_id": "transform"}, {"entity_type": "org"}, {"product_id": "other"}, {"enforcement_mode": "soft"}):
        assert (await client.put(URL, json={**body, **extra}, headers={"If-None-Match": "*"})).status_code == 422
    assert (await client.get(URL.replace("product-one", "other-product"))).status_code == 404
    assert (await client.get(URL.replace("daily", "run"))).status_code == 422
    access.side_effect = HTTPException(403, detail={"code": "project_budget_forbidden"})
    assert (await client.put(URL, json=body, headers={"If-None-Match": "*"})).status_code == 403
    actor.account_type = "service"
    assert (await client.get(URL)).status_code == 403


def test_wa_guard_selected_and_other_services_preserved():
    from src.budget.transform_budget import require_transform_budget
    from src.l5_integration import GatewayConfigurationBackend

    backend = GatewayConfigurationBackend.__new__(GatewayConfigurationBackend)
    assert backend.budget_guard("well_architected") is require_well_architected_budget
    assert backend.budget_guard("transform") is require_transform_budget
    for service in ("devops", "finops"):
        assert backend.budget_guard(service) == backend._require_devops_budget
