"""Monthly dispatch reaches the installed Product admission with retained consent."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from sqlalchemy import func, select

from l5_services.events.periodic import produce_due_schedules
from l5_services.models import Configuration, ConfigurationVersion, EventReceipt, Run
from l5_services.models.schedule import ScheduleState
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal import l5_schedule_routes
from src.shared.models.budget import BudgetConfig
from src.shared.models.vault import CredentialServiceDelegation
from test_finops_binding import adopted_scenario as adopted_scenario
from test_finops_binding import configuration_scenario as configuration_scenario

PATH = "/internal/v1/l5/finops/schedule-admissions"


@pytest.fixture
async def monthly(adopted_scenario, app, monkeypatch):
    state = adopted_scenario
    operation = await state["adopt"](1, "finops_schedule_adopt_0001")
    assert operation["state"] == "succeeded"
    trigger = {"trigger_id": "monthly-cost", "kind": "schedule", "enabled": True,
        "capability": "cost_inquiry", "binding_id": operation["binding_id"], "source_refs": [],
        "schedule": "0 0 1 * *", "period_template": "previous_closed_month", "template_revision": 1,
        "question": "What were the previous month's cost drivers?",
        "query_template": {"metric": "UnblendedCost", "granularity": "MONTHLY", "group_by": ["SERVICE"], "currency": "USD"}}
    original = await state["client"].get(state["path"] + "/configuration")
    saved = await state["client"].put(state["path"] + "/configuration", json={**state["selected"], "triggers": [trigger]},
        headers={"Idempotency-Key": "finops_schedule_save_0001", "If-Match": original.headers["etag"]})
    assert saved.status_code == 200, saved.text
    assert (await state["adopt"](saved.json()["revision"], "finops_schedule_adopt_0002"))["state"] == "succeeded"
    owner = state["actors"][0]
    async with state["sessions"]() as db:
        version = await db.get(ConfigurationVersion, (owner.org_id, saved.json()["configuration_id"], saved.json()["revision"]))
        config = await db.get(Configuration, (owner.org_id, saved.json()["configuration_id"]))
        grant = await db.get(CredentialServiceDelegation, "finops-root-example")
        grant.visibility = version.settings["visibility"]
        grant.execution_scope = {
            **{field: deepcopy(getattr(grant, field)) for field in (
                "tenant_id", "product_id", "project_id", "service_id", "credential_id", "created_by",
                "binding_generation", "visibility", "operations", "capabilities", "sources")},
            "configuration_id": config.configuration_id, "configuration_revision": version.revision,
            "configuration_hash": version.hash, "region": version.settings["region"],
            "provider_account_id": state["identity"]["account_id"], "provider_role_arn": state["identity"]["role_arn"],
            "binding_id": operation["binding_id"],
        }
        # A normal save need not be rewritten as ready to participate in repair.
        version.state = "needs_input"
        await db.commit()
    state["actor"] = owner.model_copy(update={"account_type": "service", "auth_source": "iam", "scope": "internal",
        "org_id": "platform-example", "user_id": "finops-repair", "agent_registry_id": "l5-finops-repair",
        "credential_scopes": ["l5:contribution-repair", "l5:schedule-admission"]})

    async def iam(request: Request):
        request.state.token_context = state["actor"]

    app.dependency_overrides[verify_internal_or_irsa] = iam
    tick = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    state["now"] = tick

    class Clock:
        @staticmethod
        def now(tz):
            return state["now"]

    monkeypatch.setattr(l5_schedule_routes, "datetime", Clock)
    assert await produce_due_schedules(state["worker"], now=tick) == 1
    assert await produce_due_schedules(state["worker"], now=tick) == 0
    async with state["sessions"]() as db:
        receipt = await db.scalar(select(EventReceipt))
        assert receipt.state == "pending", receipt.reason
        state["body"] = {field: getattr(receipt, field) for field in ("tenant_id", "product_id", "project_id", "trigger_id", "event_id")}
        state["configuration_id"], state["revision"] = receipt.configuration_id, receipt.configuration_revision
    return state


async def test_monthly_product_admission_is_scoped_and_replays_once(monthly):
    state = monthly
    first = await state["client"].post(PATH, json=state["body"])
    assert first.status_code == 200, first.text
    replay = await state["client"].post(PATH, json=state["body"])
    assert replay.status_code == 200 and replay.json() == first.json(), replay.text
    async with state["sessions"]() as db:
        assert await db.scalar(select(func.count()).select_from(Run)) == 1
        run = await db.get(Run, (state["body"]["tenant_id"], first.json()["run_id"]))
        assert run.admission["actor_type"] == "service"
        assert run.admission["actor_id"] == state["actors"][0].user_id
        assert run.admission["causal_origin"] == "schedule"
        assert run.admission["provider_identity"] == state["identity"]
        assert run.input["query"]["end"] == state["now"].date().isoformat()
        assert run.admission["billing_scope"]["account_ids"] == [state["identity"]["account_id"]]
        assert run.admission["delegation_id"] != "finops-root-example"
        cursor = await db.scalar(select(ScheduleState))
        assert cursor.next_due_at.replace(tzinfo=UTC) > state["now"]


@pytest.mark.parametrize("change", ["legacy", "revoked", "expired", "configuration", "binding", "scope", "budget", "disabled", "worker", "repair_scope", "future", "policy", "billing"])
async def test_monthly_admission_denies_changed_authority_without_run(monthly, monkeypatch, change):
    state = monthly
    async with state["sessions"]() as db:
        grant = await db.get(CredentialServiceDelegation, "finops-root-example")
        version = await db.get(ConfigurationVersion, (state["body"]["tenant_id"], state["configuration_id"], state["revision"]))
        if change == "legacy":
            grant.execution_scope = None
        elif change == "revoked":
            grant.revoked_at = datetime.now(UTC)
        elif change == "expired":
            grant.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif change == "configuration":
            config = await db.get(Configuration, (state["body"]["tenant_id"], state["configuration_id"]))
            config.current_revision += 1
        elif change == "binding":
            grant.binding_generation += 1
        elif change == "scope":
            grant.execution_scope = {**grant.execution_scope, "configuration_hash": "0" * 64}
        elif change == "budget":
            budget = await db.get(BudgetConfig, "finops-budget-example")
            budget.budget_amount_usd = 0
        elif change == "disabled":
            monkeypatch.setenv("L5_FINOPS_ADMISSION_ENABLED", "false")
        elif change == "worker":
            state["actor"] = state["actor"].model_copy(update={"agent_registry_id": "l5-security-repair"})
        elif change == "repair_scope":
            state["actor"] = state["actor"].model_copy(update={"credential_scopes": ["l5:contribution-repair"]})
        elif change == "future":
            state["now"] -= timedelta(seconds=1)
        elif change == "policy":
            version.settings = {**version.settings, "limits": {"deadline_seconds": 300}}
        elif change == "billing":
            version.settings = {**version.settings, "finops": {**version.settings["finops"], "billing_scope": {
                **version.settings["finops"]["billing_scope"], "account_ids": ["000000000001"]}}}
        await db.commit()
    response = await state["client"].post(PATH, json=state["body"])
    assert response.status_code in {403, 404, 409}, response.text
    async with state["sessions"]() as db:
        assert await db.scalar(select(func.count()).select_from(Run)) == 0


async def test_monthly_request_cannot_supply_owner_or_billing_scope(monthly):
    response = await monthly["client"].post(PATH, json={**monthly["body"], "owner_id": "forged", "billing_scope": {}})
    assert response.status_code == 422


@pytest.mark.parametrize("revoked", [False, True])
async def test_installed_worker_repair_reaches_gateway_and_does_not_retry_denied_consent(monthly, monkeypatch, revoked):
    from l5_services import runtime_finops, runtime_support
    from l5_services.events.recovery import repair_pending_events

    state = monthly
    if revoked:
        async with state["sessions"]() as db:
            grant = await db.get(CredentialServiceDelegation, "finops-root-example")
            grant.revoked_at = datetime.now(UTC)
            await db.commit()
    monkeypatch.setattr(runtime_support, "gateway_transport", lambda: state["client"])
    service = runtime_finops.factory()
    assert await repair_pending_events(service, now=state["now"]) == (0 if revoked else 1)
    assert await repair_pending_events(service, now=state["now"] + timedelta(minutes=2)) == 0
    async with state["sessions"]() as db:
        receipt = await db.scalar(select(EventReceipt))
        assert receipt.state == ("rejected" if revoked else "admitted")
        assert receipt.recovery_attempts == 1
        if revoked:
            assert receipt.reason == "delegation_denied"
        assert await db.scalar(select(func.count()).select_from(Run)) == (0 if revoked else 1)


@pytest.mark.parametrize("change", [None, "source", "revision", "consent"])
async def test_scheduled_optional_context_stays_bound_to_receipt(monkeypatch, change):
    from fastapi import HTTPException
    from src.products import l5_admission_capture

    source = {"record_type": "document", "record_id": "example-document", "record_revision": "1"}
    actor = SimpleNamespace(account_type="service")
    grant = SimpleNamespace(created_by="owner-example", id="child-example", tenant_id="tenant-example")
    verified = {"scope": {"tenant_id": "tenant-example", "relationship_revision": "1"},
        "actor_id": grant.created_by, "actor_type": "service", "trigger": {"trigger_id": "monthly-example"},
        "configuration_id": "config-example", "configuration_revision": 2,
        "source_refs": [source], "event_id": "schedule:2026-11-01T00:00:00Z"}
    receipt = SimpleNamespace(state="pending", event_kind="schedule", idempotency_key="receipt-example",
        configuration_id=verified["configuration_id"], configuration_revision=2, run_input={"sources": [source]})
    if change == "source":
        receipt.run_input = {"sources": [{**source, "record_id": "foreign-document"}]}
    elif change == "revision":
        receipt.configuration_revision = 1
    permission = AsyncMock(return_value=None if change == "consent" else grant)
    monkeypatch.setattr(l5_admission_capture, "schedule_product_scope", permission)
    db = SimpleNamespace(get=AsyncMock(return_value=receipt), scalar=AsyncMock(return_value=SimpleNamespace(relationship_revision=1)))
    client = l5_admission_capture.GatewayAdmissionSourceClient(db, actor, grant.id, verified,
        "submit", "receipt-example", service_id="finops")
    if change:
        with pytest.raises(HTTPException) as denied:
            await client.scoped_product("product-example", "project-example", grant)
        assert denied.value.status_code == 404
    else:
        await client.scoped_product("product-example", "project-example", grant)
        assert db.get.await_args.args[1] == ("tenant-example", "product-example", "project-example", "finops",
            "monthly-example", verified["event_id"])
        permission.assert_awaited_once_with(db, actor, grant.id, "product-example", "project-example", "source:pin")
