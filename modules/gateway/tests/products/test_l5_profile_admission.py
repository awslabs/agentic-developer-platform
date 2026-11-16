"""Product edits fence manual and scheduled WA/Transform work before provider I/O."""

import pytest
from l5_services.models import Run
from sqlalchemy import func, select

from src.shared.models.vault import CredentialServiceDelegation
from tests.products.test_transform_backend import transform_gateway as transform_gateway
from tests.products.test_transform_schedule_admission import periodic_transform as periodic_transform
from tests.products.test_wa_backend_authority import installed_wa as installed_wa
from tests.products.test_wa_schedule_admission import periodic_wa as periodic_wa

__all__ = ["installed_wa", "periodic_wa", "transform_gateway", "periodic_transform"]


async def change_product(client, state, change):
    path = f"/v1/products/{state.template.product_id}/projects/{state.template.project_id}"
    profile = (await client.get(path)).json()
    if change == "sibling_handoff":
        response = await client.put(
            path + "/services/devops/configuration",
            json={
                "service_id": "devops",
                "capabilities": ["investigation"],
                "enabled": False,
                "triggers": [],
                "devops": {"space_mode": "create", "accounts": [], "integrations": []},
            },
            headers={"Idempotency-Key": "profile-sibling-handoff-0001", "If-None-Match": "*"},
        )
        assert response.status_code == 201, response.text
        assert response.json()["handoff_state"] == "linked"
    else:
        configuration = profile["configuration"]
        if change == "classification":
            configuration["governance"] = {**configuration.get("governance", {}), "data_classification": "restricted"}
        else:
            configuration["selected_capabilities"] = [{**item, "ownership_mode": "not_applicable"} for item in configuration["selected_capabilities"]]
        response = await client.patch(
            path + "/configuration",
            json={"configuration": configuration},
            headers={"Idempotency-Key": "profile-input-change-0001", "If-Profile-Revision": str(profile["revision"])},
        )
        assert response.status_code == 200, response.text


async def verify_admission(response, db, state, change, accepted_status):
    accepted = change == "sibling_handoff"
    assert response.status_code == (accepted_status if accepted else 409), response.text
    if not accepted:
        expected = "capability_not_selected" if change == "capability" else "profile_revision_stale"
        assert response.json()["detail"]["code"] == expected, response.text
    assert await db.scalar(select(func.count()).select_from(Run)) == int(accepted)
    assert await db.scalar(
        select(func.count())
        .select_from(CredentialServiceDelegation)
        .where(
            CredentialServiceDelegation.parent_delegation_id == state.template.id,
            CredentialServiceDelegation.operation_id.is_(None),
        )
    ) == int(accepted)
    if not accepted:
        if hasattr(state, "calls"):
            assert state.calls == [] and state.queue == [] and state.native_reads == []
        else:
            assert state.s3_calls == [] and state.captures == [] and state.publish.await_count == 0


@pytest.mark.parametrize("change", ["classification", "capability", "sibling_handoff"])
async def test_wa_manual_requires_current_product_inputs(installed_wa, test_client, db_session, change):
    state = installed_wa
    await change_product(test_client, state, change)
    if change == "classification":
        # Stale inherited inputs block work, but retain binding setup/recovery.
        _, authority = await state.backend.binding_authority(state.product_id, state.project_id, "well_architected")
        assert authority["configuration_id"] == "wa-config"
    state.calls.clear()
    response = await test_client.post(state.path + "/runs", json=state.input, headers={"Idempotency-Key": "profile-wa-manual-0001"})
    await verify_admission(response, db_session, state, change, 202)


@pytest.mark.parametrize("change", ["classification", "capability", "sibling_handoff"])
async def test_wa_schedule_requires_current_product_inputs(periodic_wa, test_client, db_session, change):
    state = periodic_wa
    await change_product(test_client, state, change)
    state.calls.clear()
    response = await test_client.post("/internal/v1/l5/well-architected/schedule-admissions", json=state.body)
    await verify_admission(response, db_session, state, change, 200)


@pytest.mark.parametrize("change", ["classification", "capability", "sibling_handoff"])
async def test_transform_manual_requires_current_product_inputs(transform_gateway, test_client, db_session, change):
    state = transform_gateway
    await change_product(test_client, state, change)
    state.s3_calls.clear()
    response = await test_client.post(state.path + "/runs", json=state.body, headers={"Idempotency-Key": "profile-transform-manual-0001"})
    await verify_admission(response, db_session, state, change, 202)


@pytest.mark.parametrize("change", ["classification", "capability", "sibling_handoff"])
async def test_transform_schedule_requires_current_product_inputs(periodic_transform, test_client, db_session, change):
    state = periodic_transform
    await change_product(test_client, state, change)
    state.s3_calls.clear()
    response = await test_client.post("/internal/v1/l5/transform/schedule-admissions", json=state.body)
    await verify_admission(response, db_session, state, change, 200)
