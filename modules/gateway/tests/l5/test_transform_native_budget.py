"""Native allowances stay scoped, serialize and survive unknown paid outcomes."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from l5_services.models.base import Base
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.evidence import ProviderObservation
from l5_services.models.run import Run
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.admin.config import AdminRole
from src.auth.dependencies import get_current_user
from src.budget.transform_budget import exposure, policy_reference, require_transform_budget
from src.products import transform_budget_routes as routes
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.budget import BudgetConfig, BudgetUsage
from src.shared.schemas.auth import TokenContext

NOW = datetime(2026, 11, 14, 12, tzinfo=UTC)
SCOPE = {"tenant_id": "tenant-one", "project_id": "project-one", "product_id": "product-one"}
URL = "/v1/products/product-one/projects/project-one/services/transform/budget/daily"


async def create_schema(engine):
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        for model in (BudgetConfig, BudgetUsage, AuditLog):
            await connection.run_sync(model.__table__.create)


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'budget.db'}")
    await create_schema(engine)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def setup(db, *, tenant="tenant-one", service="transform"):
    existing = await db.scalar(
        select(Configuration.configuration_id).where(
            Configuration.tenant_id == tenant,
            Configuration.service_id == service,
            Configuration.product_id == "product-one",
            Configuration.project_id == "project-one",
        )
    )
    if existing:
        return existing
    config_id = str(uuid4())
    db.add(
        Configuration(
            tenant_id=tenant,
            configuration_id=config_id,
            product_id="product-one",
            project_id="project-one",
            service_id=service,
            relationship_revision="1",
            owner_id="owner-one",
            current_revision=1,
            handoff_state="linked",
        )
    )
    await db.flush()
    db.add(
        ConfigurationVersion(
            tenant_id=tenant, configuration_id=config_id, revision=1, settings={}, inherited_fields=[], gaps=[], state="ready", hash="a" * 64
        )
    )
    await db.flush()
    return config_id


async def budget(db, *, amount="10", **overrides):
    row = BudgetConfig(
        **{
            "id": str(uuid4()),
            "org_id": "tenant-one",
            "entity_type": "native_service",
            "entity_id": "transform",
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


async def admitted_run(db, *, amount="4", admitted=NOW, tenant="tenant-one", service="transform", origin="adp_submitted"):
    config = await setup(db, tenant=tenant, service=service)
    row = Run(
        tenant_id=tenant,
        run_id=str(uuid4()),
        product_id="product-one",
        project_id="project-one",
        service_id=service,
        configuration_id=config,
        configuration_revision=1,
        binding_id="binding-one",
        trigger_id="manual",
        binding_generation=1,
        input={"service_id": service},
        admission={"admitted_at": admitted.isoformat(), "limits": {"max_cost": amount, "policy_ref": {"record_id": "deleted-legacy-org-budget"}}},
        origin=origin,
        state="running",
        provider_state="running",
        deadline_at=admitted + timedelta(hours=1),
    )
    db.add(row)
    await db.flush()
    return row


async def candidate(db, *, amount="3", admitted=NOW):
    config = await setup(db)
    operation_id = str(uuid4())
    row = SetupIntent(
        tenant_id="tenant-one",
        operation_id=operation_id,
        product_id="product-one",
        project_id="project-one",
        service_id="transform",
        actor_id="owner-one",
        idempotency_key=operation_id,
        configuration_id=config,
        scope=SCOPE,
        request={
            "action": "qualify_transform",
            "admitted_at": admitted.isoformat(),
            "limits": {"max_cost": amount, "policy_ref": {"record_id": "deleted-legacy-budget"}},
            "selection": {"max_cost": amount},
        },
        authorization={},
        intent_hash="a" * 64,
    )
    operation = BindingOperation(
        tenant_id="tenant-one", operation_id=operation_id, action="qualify_transform", state="outcome_unknown", revision=1, gaps=[]
    )
    db.add_all([row, operation])
    await db.flush()
    return row, operation


async def terminal(db, run, at, *, native_id="native-one", matched=True):
    native = {
        "tenant_id": run.tenant_id,
        "project_id": run.project_id,
        "native_id": native_id,
        "attempt_token": "attempt",
        "input_hash": "a" * 64,
        "executor_uid": "executor",
    }
    run.native_job_ref, run.provider_state = native, "completed"
    db.add(
        ProviderObservation(
            tenant_id=run.tenant_id,
            observation_id=str(uuid4()),
            run_id=run.run_id,
            work_id=str(uuid4()),
            observed_at=at,
            payload={"outcome": "completed", "native_job_ref": native if matched else {**native, "native_id": "other"}},
        )
    )
    await db.flush()


def limits(row, amount="1"):
    return {"max_cost": amount, "policy_ref": policy_reference(row, "project-one")}


async def test_only_transform_admissions_count_including_deleted_legacy_policy(sessions):
    async with sessions() as db:
        row = await budget(db)
        await admitted_run(db)
        await candidate(db)
        await admitted_run(db, amount="900", service="finops")
        await admitted_run(db, amount="900", tenant="other-tenant")
        await admitted_run(db, amount="900", origin="native")
        db.add(
            BudgetUsage(
                id="org-model-spend",
                org_id="tenant-one",
                entity_type="org",
                entity_id="tenant-one",
                period_type="daily",
                period_start=NOW.date(),
                total_cost_usd=Decimal("9000"),
            )
        )
        await db.commit()
        value = await exposure(db, "tenant-one", "daily", NOW)
        assert value["exposure_usd"] == 7 and value["current_period_admissions"] == 2
        assert value["observed_native_cost_usd"] is None
        assert await require_transform_budget(db, limits(row, "3"), SCOPE, NOW, AsyncMock(return_value=None)) is None
        with pytest.raises(HTTPException, match="409") as error:
            await require_transform_budget(db, limits(row, "3.01"), SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "budget_exhausted"
        budget_id = row.id
        await db.rollback()
        # Recreating a policy cannot erase admissions that reference deleted IDs.
        await db.delete(await db.get(BudgetConfig, budget_id))
        await db.flush()
        replacement = await budget(db, amount="7")
        with pytest.raises(HTTPException):
            await require_transform_budget(db, limits(replacement), SCOPE, NOW, AsyncMock(return_value=None))


@pytest.mark.parametrize(
    "field,value",
    [
        ("entity_type", "org"),
        ("entity_id", "finops"),
        ("org_id", "other-tenant"),
        ("enforcement_mode", "soft"),
        ("period_type", "run"),
    ],
)
async def test_noncanonical_policy_is_rejected(sessions, field, value):
    async with sessions() as db:
        row = await budget(db, **{field: value})
        selected = limits(row)
        selected["policy_ref"]["tenant_id"] = "tenant-one"
        with pytest.raises(HTTPException) as error:
            await require_transform_budget(db, selected, SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "transform_budget_unavailable"


@pytest.mark.parametrize(
    "field,value",
    [("project_id", "other-project"), ("record_revision", "stale"), ("source_connection_id", "some-connection"), ("record_type", "org")],
)
async def test_exact_policy_reference_required(sessions, field, value):
    async with sessions() as db:
        row = await budget(db)
        selected = limits(row)
        selected["policy_ref"][field] = value
        with pytest.raises(HTTPException):
            await require_transform_budget(db, selected, SCOPE, NOW, AsyncMock(return_value=None))


@pytest.mark.parametrize(
    "bad", [None, {}, {"admitted_at": NOW.isoformat(), "limits": {"max_cost": "NaN"}}, {"admitted_at": NOW.isoformat(), "limits": {"max_cost": "-1"}}]
)
async def test_unreadable_legacy_exposure_refuses_admission_and_authoring(sessions, bad):
    async with sessions() as db:
        run = await admitted_run(db)
        run.admission = bad
        await db.flush()
        with pytest.raises(HTTPException) as error:
            await exposure(db, "tenant-one", "daily", NOW)
        assert error.value.detail["code"] == "transform_budget_unavailable"


async def test_utc_rollover_preserves_unknown_and_original_period_without_double_counting(sessions):
    midnight = NOW.replace(hour=0)
    before = midnight - timedelta(minutes=1)
    async with sessions() as db:
        known = await admitted_run(db, amount="2", admitted=before)
        await terminal(db, known, before + timedelta(seconds=30))
        # A later collection cannot move the original native terminal time.
        await terminal(db, known, NOW)
        unknown = await admitted_run(db, amount="3", admitted=before)
        unknown.state = "expired"
        await admitted_run(db, amount="4", admitted=midnight)
        wrong_native = await admitted_run(db, amount="5", admitted=before)
        await terminal(db, wrong_native, before + timedelta(seconds=30), matched=False)
        crossed = await admitted_run(db, amount="6", admitted=before)
        await terminal(db, crossed, midnight + timedelta(seconds=1))
        await db.flush()
        value = await exposure(db, "tenant-one", "daily", NOW)
        assert value["committed_allowance_usd"] == 4
        assert value["retained_allowance_usd"] == 14
        assert value["historical_terminal_allowance_usd"] == 2
        assert value["observed_native_cost_usd"] is None
        tomorrow = await exposure(db, "tenant-one", "daily", NOW + timedelta(days=1))
        assert tomorrow["committed_allowance_usd"] == 0
        assert tomorrow["retained_allowance_usd"] == 12  # 3 + 4 + 5 still can incur native charges.
        assert tomorrow["historical_terminal_allowance_usd"] == 8
        assert known.admission["limits"]["max_cost"] == "2"  # Original reservation remains intact.


async def test_candidate_terminal_proof_needs_completed_work_and_deduplicates_redelivery(sessions):
    previous = NOW - timedelta(days=1)
    async with sessions() as db:
        intent, operation = await candidate(db, admitted=previous)
        operation.state = "succeeded"
        operation.readback_ref = {"terminal_observed": True, "native_id": "native-one", "artifact": {"version": "1"}}
        await db.flush()
        assert (await exposure(db, "tenant-one", "daily", NOW))["retained_allowance_usd"] == 3
        for generation in (1, 2):
            db.add(
                SetupWork(
                    tenant_id="tenant-one",
                    work_id=str(uuid4()),
                    operation_id=intent.operation_id,
                    generation=generation,
                    due_at=previous,
                    completed_at=previous + timedelta(minutes=1),
                )
            )
        await db.flush()
        value = await exposure(db, "tenant-one", "daily", NOW)
        assert value["retained_allowance_usd"] == 0 and value["historical_terminal_allowance_usd"] == 3


@pytest.fixture
async def api(sessions, monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    actor = TokenContext(
        user_id="owner-one", org_id="tenant-one", team_id="", department_id="", account_type="human", expires_at=NOW + timedelta(days=1000)
    )
    access = SimpleNamespace(check_permission=AsyncMock(), get_user_role=AsyncMock(return_value=(AdminRole.ORG_ADMIN, "tenant-one", None)))
    monkeypatch.setattr(routes, "AccessControl", lambda _: access)
    monkeypatch.setattr(routes, "accessible_project", AsyncMock(return_value=(SimpleNamespace(id="product-one"), None, True, True)))
    app.dependency_overrides[get_current_user] = lambda: actor

    async def session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, actor, access


async def test_authoring_requires_inspected_revision_and_refuses_below_exact_exposure(api, sessions):
    client, _, _ = api
    async with sessions() as db:
        await admitted_run(db, amount="7", admitted=datetime.now(UTC) - timedelta(minutes=1))
        await db.commit()
    absent = (await client.get(URL)).json()
    assert absent["policy_ref"] is None and absent["exposure_usd"] == 7
    body = {"budget_amount_usd": "6.99", "reason": "Bound Transform only"}
    assert (await client.put(URL, json=body)).status_code == 428
    refused = await client.put(URL, json=body, headers={"If-None-Match": "*"})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "transform_budget_below_exposure"
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(BudgetConfig)) == 0
    equal = await client.put(URL, json={**body, "budget_amount_usd": "7"}, headers={"If-None-Match": "*"})
    assert equal.status_code == 200, equal.text
    value = equal.json()
    assert value["remaining_allowance_usd"] == 0 and value["budget_exceeded"] is False
    assert value["observed_native_cost_usd"] is None and value["entity_type"] == "native_service"
    assert (await client.put(URL, json=body, headers={"If-None-Match": "*"})).status_code == 412
    assert (await client.put(URL, json=body, headers={"If-Match": '"stale"'})).status_code == 412
    changed = await client.put(URL, json={**body, "budget_amount_usd": "8"}, headers={"If-Match": equal.headers["etag"]})
    assert changed.status_code == 200 and changed.headers["etag"] != equal.headers["etag"]
    async with sessions() as db:
        with pytest.raises(HTTPException):
            await require_transform_budget(
                db, {"max_cost": "1", "policy_ref": value["policy_ref"]}, SCOPE, datetime.now(UTC), AsyncMock(return_value=None)
            )
        assert await db.scalar(select(func.count()).select_from(AuditLog)) == 2


async def test_authoring_cannot_select_other_entity_or_disable_enforcement(api):
    client, _, _ = api
    body = {"budget_amount_usd": "10", "reason": "Bound native allowance"}
    for extra in ({"entity_id": "finops"}, {"entity_type": "org"}, {"org_id": "other-tenant"}, {"enforcement_mode": "soft"}):
        response = await client.put(URL, json={**body, **extra}, headers={"If-None-Match": "*"})
        assert response.status_code == 422
    assert (await client.get(URL.replace("daily", "run"))).status_code == 422
    assert (await client.get(URL.replace("product-one", "other-product"))).status_code == 404


@pytest.mark.parametrize("role", [AdminRole.MEMBER, AdminRole.DEPT_ADMIN])
async def test_tenant_feature_budget_requires_tenant_administrator(api, role):
    client, actor, access = api
    access.get_user_role.return_value = (role, "tenant-one", None)
    assert (await client.get(URL)).status_code == 403
    assert (await client.put(URL, json={"budget_amount_usd": "10", "reason": "test"}, headers={"If-None-Match": "*"})).status_code == 403
    actor.account_type = "service"
    access.get_user_role.return_value = (AdminRole.PLATFORM_ADMIN, None, None)
    assert (await client.get(URL)).status_code == 403


async def test_replay_does_not_reserve_twice_or_need_a_new_budget_revision(sessions):
    async with sessions() as db:
        row = await budget(db, amount="1")
        selected = limits(row)
        run = await admitted_run(db, amount="1")
        row.updated_at += timedelta(seconds=1)
        await db.flush()
        assert await require_transform_budget(db, selected, SCOPE, NOW, AsyncMock(return_value=run)) is run
        assert (await exposure(db, "tenant-one", "daily", NOW))["exposure_usd"] == 1


async def test_selecting_monthly_reference_does_not_bypass_daily_feature_cap(sessions):
    async with sessions() as db:
        await budget(db, amount="1")
        monthly = await budget(db, amount="100", period_type="monthly")
        with pytest.raises(HTTPException) as error:
            await require_transform_budget(db, limits(monthly, "2"), SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "budget_exhausted"
        assert error.value.detail["period_type"] == "daily"


async def test_generic_budget_surfaces_do_not_author_or_misreport_native_cost(sessions):
    from pydantic import ValidationError

    from src.admin.exceptions import ResourceNotFoundError
    from src.admin.schemas import BudgetCreateRequest
    from src.admin.service import AdminService
    from src.budget.read_authorization import BudgetReadScope
    from src.budget.service import BudgetService
    from src.shared.exceptions import ValidationError as BudgetValidationError
    from src.shared.schemas.budget import BudgetCreateRequest as GenericBudgetCreateRequest
    from src.shared.schemas.budget import BudgetUpdateRequest

    with pytest.raises(ValidationError):
        BudgetCreateRequest(entity_type="native_service", entity_id="transform", period_type="daily", budget_amount_usd="10")
    async with sessions() as db:
        native = await budget(db)
        native_id = native.id
        original_revision = native.updated_at
        await db.commit()
        generic = BudgetService(db)
        with pytest.raises(BudgetValidationError):
            await generic.create_budget(
                GenericBudgetCreateRequest(entity_type="native_service", entity_id="arbitrary", period_type="daily", budget_amount_usd="10"),
                "tenant-one",
            )
        with pytest.raises(BudgetValidationError):
            await generic.update_budget(native_id, BudgetUpdateRequest(budget_amount_usd="1", enforcement_mode="soft"), "tenant-one")
        with pytest.raises(BudgetValidationError):
            await generic.delete_budget(native_id, "tenant-one")
        await db.refresh(native)
        assert native.budget_amount_usd == 10 and native.enforcement_mode == "hard"
        assert routes.aware(native.updated_at) == original_revision
        with pytest.raises(ResourceNotFoundError):
            await AdminService(db).resolve_budget_target("tenant-one", "native_service", "transform")
        scope = BudgetReadScope(db, SimpleNamespace(org_id="tenant-one"), AsyncMock(), AdminRole.PLATFORM_ADMIN, frozenset())
        assert not await scope.allows("native_service", "transform")
        assert not await scope.allows("native_service", "finops")


def test_transform_guard_selected_for_submission_retry_and_schedule():
    from src.l5_integration import GatewayConfigurationBackend

    backend = GatewayConfigurationBackend.__new__(GatewayConfigurationBackend)
    assert backend.budget_guard("transform") is require_transform_budget
    for service in ("devops", "finops", "well_architected"):
        assert backend.budget_guard(service) == backend._require_devops_budget
