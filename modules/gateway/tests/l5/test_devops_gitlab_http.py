"""Literal DevOps routes retain the production dependency and owner boundary."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from src import l5_devops_gitlab_setup, l5_integration

BASE = "/v1/products/product/projects/project/services/devops/bindings/binding/code-review/gitlab"
REFERENCE = {
    "tenant_id": "tenant",
    "project_id": "project",
    "source_connection_id": "product",
    "record_type": "repository_commit",
    "record_id": "31",
    "record_revision": "a" * 40,
}
SETUP = {
    "configuration_revision": 3,
    "credential_revision": 2,
    "repository_ref": REFERENCE,
    "automatic_review": False,
    "verification_testing": True,
    "review_depth": "verification-testing",
    "acknowledge_credential_export": True,
}
INSPECT = {"configuration_revision": 3, "repository_ref": REFERENCE, "change_number": 7}
ROUTES = [("GET", "", None), ("GET", "/operation", None), ("POST", "/inspect", INSPECT), ("POST", "", SETUP), ("POST", "/reconcile", SETUP)]
KEY = "original_gitlab_setup_key"


@pytest.fixture
def gitlab_http(monkeypatch):
    app = FastAPI()
    app.include_router(l5_integration.router)
    actor = SimpleNamespace(org_id="tenant", user_id="owner")
    operation = SimpleNamespace(
        operation_id="operation",
        binding_id="binding",
        action="connect_gitlab_code_review",
        state="registered",
        revision=2,
        gaps=[],
        readback_ref=None,
        creation_receipt={"service_id": "native-service"},
    )
    intent = SimpleNamespace(actor_id="owner", product_id="product", project_id="project", request=SETUP, idempotency_key=KEY)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [(intent, operation)])), get=AsyncMock(side_effect=[intent, operation])
    )
    app.dependency_overrides[l5_integration.l5_actor] = lambda: actor
    app.dependency_overrides[l5_integration.get_db] = lambda: db
    selected = SimpleNamespace(db=db, actor=actor, devops_operational_reviews=AsyncMock(return_value={"items": []}))
    construct, publisher = Mock(return_value=selected), Mock(return_value=None)
    current, binding = AsyncMock(return_value=("config", "version")), AsyncMock()
    service = Mock(return_value=SimpleNamespace(current=current, binding=binding))
    inspect = AsyncMock(return_value={"change_number": 7})
    operate = AsyncMock(return_value={"operation_id": "operation", "state": "registered"})
    monkeypatch.setattr(l5_integration, "GatewayConfigurationBackend", construct)
    monkeypatch.setattr(l5_integration, "service_publisher", publisher)
    monkeypatch.setattr(l5_devops_gitlab_setup, "DevopsService", service)
    monkeypatch.setattr(l5_devops_gitlab_setup, "inspect_change", inspect)
    monkeypatch.setattr(l5_devops_gitlab_setup, "operate", operate)
    return SimpleNamespace(
        app=app,
        actor=actor,
        db=db,
        selected=selected,
        construct=construct,
        publisher=publisher,
        current=current,
        binding=binding,
        inspect=inspect,
        operate=operate,
    )


@pytest.mark.parametrize("query", ["", "?service_id=finops"])
@pytest.mark.parametrize("method,suffix,body", ROUTES)
async def test_mounted_review_routes_bind_devops_without_a_service_query(gitlab_http, method, suffix, body, query):
    fixture = gitlab_http
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixture.app), base_url="http://test") as client:
        response = await client.request(
            method, BASE + suffix + query, json=body, headers={"X-L5-Delegation-ID": "delegation", "Idempotency-Key": KEY}
        )
    assert response.status_code == 200, response.text
    fixture.publisher.assert_called_once_with("devops")
    assert fixture.construct.call_args.args == (fixture.db, fixture.actor)
    assert fixture.construct.call_args.kwargs["delegation_id"] == "delegation"
    if method == "GET":
        fixture.current.assert_awaited_once_with("product", "project")
        fixture.binding.assert_awaited_once_with("config", "version", "binding")
        assert (response.json()["items"][0] if not suffix else response.json())["operation_id"] == "operation"
        fixture.operate.assert_not_awaited()
    else:
        call = fixture.inspect.await_args if suffix == "/inspect" else fixture.operate.await_args
        assert call.args[:4] == (fixture.selected, "product", "project", "binding")
        assert call.args[4].model_dump() == body
        if suffix != "/inspect":
            assert call.args[5] == KEY
            assert call.kwargs == ({"reconcile_only": True} if suffix == "/reconcile" else {})


@pytest.mark.parametrize("method,suffix,body", ROUTES)
async def test_review_routes_keep_actor_authentication(gitlab_http, method, suffix, body):
    def denied():
        raise HTTPException(401, "sign in")

    gitlab_http.app.dependency_overrides[l5_integration.l5_actor] = denied
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gitlab_http.app), base_url="http://test") as client:
        response = await client.request(method, BASE + suffix, json=body, headers={"Idempotency-Key": KEY})
    assert response.status_code == 401
    gitlab_http.construct.assert_not_called()
    gitlab_http.operate.assert_not_awaited()
    gitlab_http.inspect.assert_not_awaited()


@pytest.mark.parametrize("suffix", ["", "/operation"])
async def test_review_reads_keep_current_product_owner_gate(gitlab_http, suffix):
    gitlab_http.current.side_effect = HTTPException(404, detail={"code": "not_found"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gitlab_http.app), base_url="http://test") as client:
        response = await client.get(BASE + suffix)
    assert response.status_code == 404
    gitlab_http.binding.assert_not_awaited()
    gitlab_http.db.execute.assert_not_awaited()
    gitlab_http.db.get.assert_not_awaited()


def test_review_openapi_has_no_client_service_selection(gitlab_http):
    paths = gitlab_http.app.openapi()["paths"]
    prefix = "/v1/products/{product_id}/projects/{project_id}/services/devops/bindings/{binding_id}/code-review/gitlab"
    for suffix, method in [("", "get"), ("", "post"), ("/inspect", "post"), ("/reconcile", "post"), ("/{operation_id}", "get")]:
        assert not any(parameter["name"] == "service_id" for parameter in paths[prefix + suffix][method].get("parameters", []))


@pytest.mark.parametrize("service_id,status", [("devops", 200), ("security", 404)])
async def test_operational_reviews_still_use_the_path_service(gitlab_http, service_id, status):
    path = f"/v1/products/product/projects/project/services/{service_id}/bindings/binding/operational-reviews?service_id=finops"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gitlab_http.app), base_url="http://test") as client:
        response = await client.get(path)
    assert response.status_code == status, response.text
    gitlab_http.publisher.assert_called_once_with(service_id)
    if status == 200:
        gitlab_http.selected.devops_operational_reviews.assert_awaited_once_with("list", "product", "project", "binding")
    else:
        gitlab_http.selected.devops_operational_reviews.assert_not_awaited()
