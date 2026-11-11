"""FinOps trigger authority follows current Product inputs, including handoffs."""

import pytest
from sqlalchemy import func, select

from l5_services.models import Run
from src.shared.models.vault import CredentialServiceDelegation
from test_finops_schedule import PATH, monthly as monthly
from test_finops_schedule import adopted_scenario as adopted_scenario
from test_finops_schedule import configuration_scenario as configuration_scenario


@pytest.fixture
async def manual(adopted_scenario):
    state = adopted_scenario
    operation = await state["adopt"](1, "finops_profile_manual_adopt_01")
    current = await state["client"].get(state["path"] + "/configuration")
    saved = await state["client"].put(state["path"] + "/configuration", json={
        **state["selected"], "triggers": [{"trigger_id": "manual-example", "kind": "manual",
            "enabled": True, "capability": "cost_inquiry", "binding_id": operation["binding_id"], "source_refs": []}]},
        headers={"Idempotency-Key": "finops_profile_manual_save_01", "If-Match": current.headers["etag"]})
    assert saved.status_code == 200, saved.text
    revision = saved.json()["revision"]
    assert (await state["adopt"](revision, "finops_profile_manual_adopt_02"))["state"] == "succeeded"
    state["request"] = {
        "service_id": "finops", "capability": "cost_inquiry", "configuration_revision": revision,
        "binding_id": operation["binding_id"], "question": "What was spent?",
        "query": {"start": "2026-01-01", "end": "2026-02-01", "metric": "UnblendedCost",
                  "granularity": "MONTHLY", "group_by": ["SERVICE"], "currency": "USD"}}
    return state


async def change_profile(state, change):
    product = state["product"]
    if change == "classification":
        await state["revise_profile"](product, "restricted")
    elif change == "capability":
        profile = (await state["client"].get(product["profile_path"])).json()
        configuration = profile["configuration"]
        configuration["selected_capabilities"] = [
            {**entry, "ownership_mode": "not_applicable"} if entry.get("capability") == "finops" else entry
            for entry in configuration["selected_capabilities"]]
        changed = await state["client"].patch(product["profile_path"] + "/configuration", json={"configuration": configuration},
            headers={"Idempotency-Key": "finops_profile_remove_capability", "If-Profile-Revision": str(profile["revision"])})
        assert changed.status_code == 200, changed.text
    else:
        # A successful sibling configuration link advances the Product revision
        # without changing inherited purpose, sources or classification.
        linked = await state["client"].put(product["profile_path"] + "/services/devops/configuration", json={
            "service_id": "devops", "capabilities": ["investigation"], "enabled": False,
            "triggers": [], "devops": {"space_mode": "create", "accounts": [], "integrations": []}},
            headers={"Idempotency-Key": "finops_profile_sibling_handoff", "If-None-Match": "*"})
        assert linked.status_code == 201, linked.text
        assert linked.json()["handoff_state"] == "linked"
    checked = await state["client"].post(state["path"] + "/configuration/check")
    assert checked.status_code == 200, checked.text
    if change == "sibling_handoff":
        assert "profile_revision_stale" not in checked.json()["gaps"], checked.text
    else:
        assert "profile_revision_stale" in checked.json()["gaps"], checked.text
    if change == "capability":
        assert "capability_not_selected" in checked.json()["gaps"], checked.text


async def verify_admission(state, response, change, expected_status):
    accepted = change == "sibling_handoff"
    assert response.status_code == (expected_status if accepted else 409), response.text
    if not accepted:
        assert response.json()["detail"]["code"] == (
            "capability_not_selected" if change == "capability" else "profile_revision_stale"), response.text
    async with state["sessions"]() as db:
        assert await db.scalar(select(func.count()).select_from(Run)) == int(accepted)
        grants = await db.scalar(select(func.count()).select_from(CredentialServiceDelegation).where(
            CredentialServiceDelegation.parent_delegation_id == "finops-root-example",
            CredentialServiceDelegation.operation_id.is_(None)))
        assert grants == int(accepted)


@pytest.mark.parametrize("change", ["classification", "capability", "sibling_handoff"])
async def test_monthly_admission_requires_current_product_inputs(monthly, change):
    state = monthly
    await change_profile(state, change)
    observed = list(state["observations"])
    response = await state["client"].post(PATH, json=state["body"])
    await verify_admission(state, response, change, 200)
    assert state["observations"] == observed


@pytest.mark.parametrize("change", ["classification", "capability", "sibling_handoff"])
async def test_manual_admission_requires_current_product_inputs(manual, change):
    state = manual
    await change_profile(state, change)
    observed = list(state["observations"])
    response = await state["client"].post(state["path"] + "/runs", json=state["request"],
        headers={"Idempotency-Key": "finops_profile_manual_run_01"})
    await verify_admission(state, response, change, 202)
    assert state["observations"] == observed
