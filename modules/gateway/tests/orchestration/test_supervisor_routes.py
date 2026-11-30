from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from src.auth.dependencies import get_current_user
from src.orchestration import supervisor_routes as routes
from src.orchestration.models import OrchestrationDecision
from src.shared.database import get_db
from tests.orchestration import test_controls as fixtures

session = fixtures.session


@pytest.fixture
async def client(session, monkeypatch):
    context = fixtures._token_context(fixtures.ORG_A)
    app = FastAPI()
    app.include_router(routes.router, prefix="/orchestration")
    app.dependency_overrides[get_current_user] = lambda: context
    app.dependency_overrides[get_db] = lambda: session
    access = MagicMock()
    access.check_permission = AsyncMock()
    monkeypatch.setattr(routes, "AccessControl", lambda db: access)
    monkeypatch.setattr(routes, "authorize_human_session", AsyncMock(return_value=SimpleNamespace(user_id="human-1", tenant_id=fixtures.ORG_A)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as http:
        yield http, context


async def test_switch_and_history_preserve_delivery_and_reject_stale_updates(session, client):
    flow = await fixtures.seed_flow(session)
    http, _ = client
    path = f"/orchestration/flows/{flow.id}/supervisor"
    value = (await http.get(path)).json()
    assert value["enabled"] is False and value["revision"] == 0
    assert value["last_check_at"] is None and value["next_check_at"] is None
    enabled = await http.put(path, json={"enabled": True, "expected_revision": 0})
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["status"] == "paused"
    assert flow.execution_paused is True
    assert (await http.put(path, json={"enabled": False, "expected_revision": 0})).status_code == 409
    disabled = await http.put(path, json={"enabled": False, "expected_revision": 1})
    assert disabled.json()["status"] == "off"
    assert disabled.json()["next_check_at"] is None
    decisions = list(await session.scalars(select(OrchestrationDecision)))
    assert [d.kind for d in decisions] == ["supervisor_enabled", "supervisor_disabled"]


async def test_foreign_tenant_cannot_read_or_enable(session, client):
    flow = await fixtures.seed_flow(session)
    http, context = client
    context.org_id = "other-tenant"
    path = f"/orchestration/flows/{flow.id}/supervisor"
    assert (await http.get(path)).status_code == 404
    assert (await http.put(path, json={"enabled": True, "expected_revision": 0})).status_code == 404


async def test_setting_accepts_no_persona_model_or_budget_override(session, client):
    flow = await fixtures.seed_flow(session)
    response = await client[0].put(
        f"/orchestration/flows/{flow.id}/supervisor", json={"enabled": True, "expected_revision": 0, "model_id": "arbitrary", "budget": 100}
    )
    assert response.status_code == 422


async def test_switch_off_revokes_pending_guidance_without_pausing_delivery(session, client):
    from tests.orchestration.test_supervisor_safety import seeded

    flow, setting, _, _, command = await seeded(session)
    command.status = "queued"
    await session.commit()
    response = await client[0].put(f"/orchestration/flows/{flow.id}/supervisor", json={"enabled": False, "expected_revision": setting.revision})
    assert response.status_code == 200
    await session.refresh(command)
    assert command.status == "superseded"
    assert not flow.execution_paused


async def test_card_reports_each_retained_reservation_then_actual_settlement(session, client):
    from decimal import Decimal

    from tests.orchestration.test_supervisor_safety import seeded

    flow, _, _, check, _ = await seeded(session)
    path = f"/orchestration/flows/{flow.id}/supervisor"
    check.charged_usd = Decimal("2")
    await session.commit()
    value = (await client[0].get(path)).json()["checks"][0]
    assert value["reserved_usd"] == 2 and value["cost_usd"] is None
    check.charged_usd, check.cost_settled = Decimal("0.125"), True
    await session.commit()
    value = (await client[0].get(path)).json()["checks"][0]
    assert value["reserved_usd"] == 0 and value["cost_usd"] == 0.125


async def test_enabled_unconfigured_service_reports_unavailable_without_starting_a_check(session, client, monkeypatch):
    from src.orchestration.supervisor_models import FlowSupervisor, SupervisorCheck

    flow = await fixtures.seed_flow(session)
    flow.execution_paused = False
    await session.commit()
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "false")
    path = f"/orchestration/flows/{flow.id}/supervisor"
    response = await client[0].put(path, json={"enabled": True, "expected_revision": 0})
    assert response.status_code == 200
    value = response.json()
    assert value["enabled"] is True and value["status"] == "unavailable"
    assert value["readiness"]["code"] == "service_disabled"
    assert value["next_check_at"] is None and value["checks"] == []
    assert "not enabled" in value["error"]
    setting = await session.get(FlowSupervisor, flow.id)
    scheduled = setting.next_check_at
    assert scheduled is not None and setting.error is None
    assert not list(await session.scalars(select(SupervisorCheck)))
    assert (await client[0].get(path)).json()["status"] == "unavailable"
    # Restoring readiness exposes the original schedule, without a second
    # settings write, new revision, enrollment, reservation or Task admission.
    monkeypatch.setattr(routes, "readiness", AsyncMock(return_value={"status": "ready", "code": None, "message": None}))
    recovered = (await client[0].get(path)).json()
    assert recovered["status"] == "overdue" and recovered["revision"] == 1
    assert recovered["next_check_at"] is not None and recovered["error"] is None
    await session.refresh(setting)
    assert setting.next_check_at == scheduled
    assert not list(await session.scalars(select(SupervisorCheck)))


@pytest.mark.parametrize("state", ["off", "paused", "complete"])
async def test_inactive_flow_does_not_probe_or_override_readiness(session, client, monkeypatch, state):
    from tests.orchestration.test_supervisor_safety import seeded

    flow, setting, node, _, _ = await seeded(session)
    setting.enabled = state != "off"
    flow.execution_paused = state == "paused"
    node.state = "passed" if state == "complete" else "running"
    await session.commit()
    probe = AsyncMock(side_effect=AssertionError("inactive flow must not probe prerequisites"))
    monkeypatch.setattr(routes, "readiness", probe)
    value = (await client[0].get(f"/orchestration/flows/{flow.id}/supervisor")).json()
    assert value["status"] == state and value["next_check_at"] is None
    assert value["readiness"] is None
    probe.assert_not_called()
