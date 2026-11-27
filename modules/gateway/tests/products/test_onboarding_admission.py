"""Onboarding opt-in gates new writes while retaining saved observations."""

import pytest
from sqlalchemy import func, select

from src.products.models import ProductOnboardingSession, ProductOperation
from tests.products.test_i01 import HEADERS, REQUEST


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", (None, "false", "yes", "1"))
async def test_disabled_onboarding_rejects_new_work_and_keeps_saved_readback(test_client, db_session, source_member, monkeypatch, flag):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    base = f"/v1/products/{product_id}/projects/{project_id}"
    headers = {"If-Profile-Revision": "1", "Idempotency-Key": "onboarding_enabled_session_01"}
    started = await test_client.post(base + "/onboarding-sessions", json={"mode": "guided"}, headers=headers)
    assert started.status_code == 201, started.text
    session = base + "/onboarding-sessions/" + started.json()["id"]
    before = (await test_client.get(session)).json()
    operation_count = await db_session.scalar(select(func.count()).select_from(ProductOperation))
    if flag is None:
        monkeypatch.delenv("BG_PRODUCT_ONBOARDING_ENABLED")
    else:
        monkeypatch.setenv("BG_PRODUCT_ONBOARDING_ENABLED", flag)
    for method, path, body in (
        ("POST", base + "/onboarding-sessions", {"mode": "guided"}),
        ("POST", session + "/guidance", {"message": "What should I fill next?", "mode": "deterministic"}),
        ("PUT", session + "/steps/financials", {"action": "later"}),
        ("POST", session + "/discoveries", {"binding_ids": ["unselected-binding"]}),
        ("POST", session + "/handoffs", {}),
        ("POST", session + "/repository-plans", {}),
    ):
        response = await test_client.request(method, path, json=body, headers=headers)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "product_onboarding_disabled"
    assert (await test_client.get(session)).json() == before
    assert (await test_client.get(session + "/receipts")).status_code == 200
    assert (await test_client.get(base)).status_code == 200
    assert await db_session.scalar(select(func.count()).select_from(ProductOperation)) == operation_count
    assert await db_session.scalar(select(func.count()).select_from(ProductOnboardingSession)) == 1


@pytest.mark.asyncio
async def test_profile_admission_is_required_even_when_onboarding_selected(test_client, source_member, monkeypatch):
    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "false")
    response = await test_client.post("/v1/products/example/projects/example/onboarding-sessions", json={"mode": "guided"})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "product_profile_disabled"
    features = await test_client.get("/features")
    assert features.status_code == 200
    assert features.json()["features"]["product_onboarding"] is False
