"""Existing profile selection is scoped, read-only and cannot manufacture readiness."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from src import l5_wa_provider_selection as selection

ACCOUNT = "000000000000"
PROFILE = f"arn:aws:wellarchitected:us-east-1:{ACCOUNT}:agent-profile/example"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/SourceReader"
CONNECTION = {
    "tenant_id": "tenant",
    "project_id": "project",
    "source_connection_id": "connection",
    "record_type": "connection",
    "record_id": "connection",
    "record_revision": "version",
}
REQUEST = {"configuration_revision": 3, "profile_arn": PROFILE}


@pytest.fixture
def backend():
    identity = {"account_id": ACCOUNT, "region": "us-east-1", "role_arn": f"arn:aws:iam::{ACCOUNT}:role/Broker"}
    verified = {
        **identity,
        "configuration_id": "configuration",
        "configuration_revision": 3,
        "scope": {"tenant_id": "tenant", "product_id": "product", "project_id": "project"},
        "connection_ref": CONNECTION,
        "authorization": {"actor_id": "owner", "delegation_id": "grant", "delegation_revision": 1},
        "source_role_qualification": {
            **identity,
            "broker_role_arn": identity["role_arn"],
            "execution_role_arn": ROLE,
            "trust": "qualified",
            "source_permissions": "qualified",
            "support": "eligible",
        },
    }
    provider = Mock()
    provider.get_agent_profile.return_value = {
        "arn": PROFILE,
        "aggregationConfiguration": [],
        "executionRoleArn": ROLE,
        "pillars": ["SECURITY"],
        "eligibleForArchitectureGeneration": True,
    }
    provider.list_agent_contexts.return_value = {"items": []}
    value = SimpleNamespace(
        binding_authority=AsyncMock(return_value=(None, verified)),
        current=AsyncMock(
            return_value=(
                SimpleNamespace(configuration_id="configuration"),
                SimpleNamespace(revision=3, settings={"well_architected": {"execution_role_ref": {"record_id": ROLE}, "pillars": ["SECURITY"]}}),
            )
        ),
        wa_profile_client=AsyncMock(return_value=provider),
    )
    value.provider, value.verified = provider, verified
    return value


async def request(backend, body=None, service="well_architected"):
    app = FastAPI()
    app.include_router(selection.create_provider_selection_router(lambda: backend))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://example.test") as client:
        return await client.post(f"/v1/products/product/projects/project/services/{service}/configuration/profile-selection", json=body or REQUEST)


@pytest.mark.asyncio
async def test_profile_is_pinned_from_native_readback_without_mutation(backend):
    response = await request(backend)
    assert response.status_code == 200, response.text
    result = response.json()
    assert response.headers["Cache-Control"] == "no-store"
    assert result["state"] == "ready" and not result["gaps"]
    assert result["native_resource_ref"] == {
        **CONNECTION,
        "record_type": "agent_profile",
        "record_id": PROFILE,
        "record_revision": result["native_resource_ref"]["record_revision"],
    }
    assert len(result["native_resource_ref"]["record_revision"]) == 64
    assert [call[0] for call in backend.provider.mock_calls] == ["get_agent_profile", "list_agent_contexts"]
    assert backend.binding_authority.await_count == 2


@pytest.mark.asyncio
async def test_ineligible_native_profile_stays_blocked(backend):
    backend.provider.get_agent_profile.return_value["eligibleForArchitectureGeneration"] = False
    response = await request(backend)
    assert response.status_code == 200
    assert response.json()["state"] == "blocked"
    assert response.json()["gaps"] == ["provider_eligibility_unverified"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["account", "region", "revision", "service", "authority"])
async def test_rejected_selection_does_not_contact_profile(backend, change):
    body = deepcopy(REQUEST)
    service = "well_architected"
    if change == "account":
        body["profile_arn"] = PROFILE.replace(ACCOUNT, "000000000001")
    elif change == "region":
        body["profile_arn"] = PROFILE.replace("us-east-1", "us-west-2")
    elif change == "revision":
        body["configuration_revision"] = 2
    elif change == "service":
        service = "security"
    elif change == "authority":
        backend.binding_authority.side_effect = HTTPException(403, detail={"code": "delegation_denied"})
    response = await request(backend, body, service)
    assert response.status_code in {403, 404, 412}
    backend.wa_profile_client.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["configuration_revision", "connection_ref", "authorization"])
async def test_changed_authority_discards_native_observation(backend, change):
    changed = deepcopy(backend.verified)
    if change == "configuration_revision":
        changed[change] += 1
    elif change == "connection_ref":
        changed[change]["record_revision"] = "changed"
    else:
        changed[change]["delegation_revision"] += 1
    backend.binding_authority.side_effect = [(None, backend.verified), (None, changed)]
    response = await request(backend)
    assert response.status_code == 412
    assert "native_resource_ref" not in response.text


@pytest.mark.asyncio
async def test_mismatched_native_profile_is_never_returned(backend):
    backend.provider.get_agent_profile.return_value["arn"] += "-foreign"
    response = await request(backend)
    assert response.status_code == 409
    assert "foreign" not in response.text
