"""Exercise the mounted branch routes with the production backend dependency."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from src import l5_integration, l5_security_branch

BASE = "/v1/products/product/projects/project/services/security/continuum"


@pytest.fixture
def branch_http(monkeypatch):
    app = FastAPI()
    app.include_router(l5_integration.router)
    actor, db = object(), object()
    app.dependency_overrides[l5_integration.l5_actor] = lambda: actor
    app.dependency_overrides[l5_integration.get_db] = lambda: db
    selected = SimpleNamespace()
    construct = Mock(return_value=selected)
    publisher = Mock(return_value=None)
    discover = AsyncMock(return_value={"branches": [{"name": "main", "commit_sha": "a" * 40}]})
    prepare = AsyncMock(return_value={"target": {"target_id": "prepared-target"}})
    monkeypatch.setattr(l5_integration, "GatewayConfigurationBackend", construct)
    monkeypatch.setattr(l5_integration, "service_publisher", publisher)
    monkeypatch.setattr(l5_security_branch, "discover", discover)
    monkeypatch.setattr(l5_security_branch, "prepare", prepare)
    return SimpleNamespace(
        app=app, actor=actor, db=db, selected=selected, construct=construct, publisher=publisher, discover=discover, prepare=prepare
    )


@pytest.mark.parametrize("query", ["", "&service_id=finops", "&capability=code_review"])
async def test_branch_get_supplies_security_without_caller_service_id(branch_http, query):
    fixture = branch_http
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixture.app), base_url="http://test") as client:
        response = await client.get(
            BASE + "/branches?source_connection_id=installation&repository_id=123&page=2&branch=release%2Fstable" + query,
            headers={"X-L5-Delegation-ID": "delegation"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["branches"][0]["name"] == "main"
    assert response.headers["cache-control"] == "no-store"
    fixture.publisher.assert_called_once_with("security")
    assert fixture.construct.call_args.args == (fixture.db, fixture.actor)
    assert fixture.construct.call_args.kwargs["delegation_id"] == "delegation"
    fixture.discover.assert_awaited_once_with(fixture.selected, "product", "project", "installation", "123", page=2, selected="release/stable")


async def test_prepare_target_has_no_query_service_prerequisite(branch_http):
    fixture = branch_http
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixture.app), base_url="http://test") as client:
        response = await client.post(
            BASE + "/targets", json={"configuration_revision": 3, "binding_id": "binding"}, headers={"Idempotency-Key": "branch_target_http_case_01"}
        )
    assert response.status_code == 200, response.text
    assert response.json()["target"]["target_id"] == "prepared-target"
    assert response.headers["cache-control"] == "no-store"
    fixture.publisher.assert_called_once_with("security")
    args = fixture.prepare.await_args.args
    assert args[:3] == (fixture.selected, "product", "project")
    assert args[3].configuration_revision == 3
    assert args[4] == "branch_target_http_case_01"


@pytest.mark.parametrize("method,suffix", [("GET", "/branches?source_connection_id=installation&repository_id=123"), ("POST", "/targets")])
async def test_literal_security_routes_keep_actor_authentication(branch_http, method, suffix):
    def denied():
        raise HTTPException(401, "sign in")

    branch_http.app.dependency_overrides[l5_integration.l5_actor] = denied
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=branch_http.app), base_url="http://test") as client:
        response = await client.request(method, BASE + suffix, json={"configuration_revision": 3, "binding_id": "binding"})
    assert response.status_code == 401
    branch_http.construct.assert_not_called()
    branch_http.discover.assert_not_awaited()
    branch_http.prepare.assert_not_awaited()


def test_branch_openapi_does_not_advertise_a_service_query(branch_http):
    paths = branch_http.app.openapi()["paths"]
    prefix = "/v1/products/{product_id}/projects/{project_id}/services/security/continuum"
    for suffix, method in (("/branches", "get"), ("/targets", "post")):
        assert not any(parameter["name"] == "service_id" for parameter in paths[prefix + suffix][method].get("parameters", []))
