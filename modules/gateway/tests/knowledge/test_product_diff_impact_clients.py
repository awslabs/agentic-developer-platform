"""Human impact routes keep the Door result advisory and recheck authority."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Response
from pydantic import ValidationError

from src.agentauth.product_knowledge import requested_product
from src.knowledge import product_impact

PRODUCT = "11111111-1111-4111-8111-111111111111"
BINDING = "22222222-2222-4222-8222-222222222222"
DIFF = "diff --git a/app.py b/app.py\n@@ -1 +1 @@\n-old\n+new\n"


@pytest.mark.parametrize(
    ("operation", "arguments"),
    [("explain", {}), ("trace", {"target": "record"}), ("impact", {"diff": DIFF}), ("impact", {"source_binding_id": BINDING})],
)
def test_product_reads_require_product_without_disabling_legacy_impact(operation, arguments):
    with pytest.raises(HTTPException) as denied:
        requested_product(operation, arguments)
    assert denied.value.status_code == 422
    assert requested_product("impact", {"target": "app.py"}) is None


def test_product_router_keeps_impact_trace_and_map_available():
    from src.knowledge.routes import _router

    paths = {route.path for route in _router.routes if "POST" in route.methods}
    assert "/agent-context/products/{product_id}/impact" in paths
    assert "/agent-context/products/{product_id}/trace" in paths
    get_paths = {route.path for route in _router.routes if "GET" in route.methods}
    assert "/agent-context/products/{product_id}/map" in get_paths


def body():
    return product_impact.ImpactRequest(source_binding_id=BINDING, base_revision="base", head_revision="head", diff=DIFF)


async def test_human_impact_parity_and_authority_rechecked(monkeypatch):
    actor = SimpleNamespace(account_type="human", org_id="tenant", user_id="member")
    identity = {"x-owner-sub": "owner", "x-product-id": PRODUCT}
    search_identity = AsyncMock(return_value=(identity, None, "member"))
    authorize = AsyncMock()
    result = {
        "source_binding_id": BINDING,
        "base_revision": "base",
        "head_revision": "head",
        "affected": [{"file": "app.py", "edge_evidence_refs": [{"start": 1, "end": 2}]}],
        "candidate_tests": [{"file": "test_app.py", "reason": "direct_call", "advisory": True}],
        "coverage": {"test_coverage": "incomplete"},
    }
    forward = AsyncMock(return_value=Response(json.dumps(result)))
    signer = Mock(return_value="signed")
    monkeypatch.setattr(product_impact, "_search_identity", search_identity)
    monkeypatch.setattr(product_impact, "authorize_product_impact", authorize)
    monkeypatch.setattr(product_impact, "sign_door_identity", signer)
    monkeypatch.setattr(product_impact, "forward_door", forward)
    monkeypatch.setattr(product_impact, "door_config", lambda: "http://door.test")
    response = Response()
    assert await product_impact.impact_product(PRODUCT, body(), response, object(), object(), actor) == result
    assert response.headers["Cache-Control"] == "no-store"
    assert search_identity.await_count == authorize.await_count == 2
    assert authorize.await_args.kwargs == {"tenant_id": "tenant", "product_id": PRODUCT, "source_binding_id": BINDING}
    payload = json.loads(signer.call_args.kwargs["body"])
    assert payload == {"name": "impact", "arguments": {"product_id": PRODUCT, **body().model_dump()}}
    assert forward.await_args.args[2] == {"x-adp-door-identity": "signed", "content-type": "application/json"}

    authorize.reset_mock()
    authorize.side_effect = [None, HTTPException(404, "revoked")]
    with pytest.raises(HTTPException) as revoked:
        await product_impact.impact_product(PRODUCT, body(), Response(), object(), object(), actor)
    assert revoked.value.status_code == 404


async def test_human_impact_does_not_forward_denied_sources(monkeypatch):
    forward = AsyncMock()
    monkeypatch.setattr(product_impact, "forward_door", forward)
    monkeypatch.setattr(product_impact, "_search_identity", AsyncMock(return_value=({"x-product-id": PRODUCT}, None, "member")))
    monkeypatch.setattr(product_impact, "authorize_product_impact", AsyncMock(side_effect=HTTPException(404, "missing")))
    actor = SimpleNamespace(account_type="human", org_id="tenant", user_id="member")
    for product, identity in ((PRODUCT, actor), ("other", actor), (PRODUCT, SimpleNamespace(account_type="service"))):
        with pytest.raises(HTTPException) as denied:
            await product_impact.impact_product(product, body(), Response(), object(), object(), identity)
        assert denied.value.status_code == 404
    forward.assert_not_awaited()


def test_human_impact_rejects_oversized_and_unqualified_requests():
    for changes in ({"diff": "x" * 32769}, {"source_binding_id": "other"}, {"max_nodes": 201}):
        with pytest.raises(ValidationError):
            product_impact.ImpactRequest(**{**body().model_dump(), **changes})


async def test_human_api_rejects_invalid_payload_before_dispatch(monkeypatch):
    app = FastAPI()
    app.include_router(product_impact.router)
    app.dependency_overrides[product_impact.get_agent_context_db] = lambda: object()
    app.dependency_overrides[product_impact.get_db] = lambda: object()
    actor = SimpleNamespace(account_type="human", org_id="tenant", user_id="member")
    app.dependency_overrides[product_impact.get_current_user] = lambda: actor
    forward = AsyncMock()
    monkeypatch.setattr(product_impact, "forward_door", forward)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/impact", json={**body().model_dump(), "diff": "x" * 32769})
    assert response.status_code == 422
    forward.assert_not_awaited()
