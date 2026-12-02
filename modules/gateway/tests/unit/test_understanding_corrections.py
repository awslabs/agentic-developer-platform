"""Correction authority is independent of read membership and remains versioned."""

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock
from urllib.parse import quote

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient


@pytest.fixture
def routes(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "synthetic-test-key-only")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    from src.knowledge import understanding_routes

    return understanding_routes


@pytest.mark.asyncio
async def test_owner_admin_and_member_correction_authority(routes, monkeypatch):
    access = SimpleNamespace(product=SimpleNamespace(owner_user_id="owner"), member_id="owner")
    authorized = AsyncMock(return_value=access)
    append = AsyncMock(return_value={"revision": 2, "corrections": ["documented"]})
    read = AsyncMock(return_value={"revision": 2})
    monkeypatch.setattr(routes, "require_product_access", authorized)
    monkeypatch.setattr(routes.corrections, "append", append)
    monkeypatch.setattr(routes.corrections, "read", read)
    db = SimpleNamespace(commit=AsyncMock())
    actor = SimpleNamespace(org_id="tenant-one", is_admin=False, account_type="human")
    request = routes.CorrectionRequest(expected_revision=1, value={"fact": "corrected"})
    response = Response()
    result = await routes.post_correction("product-one", "item-one", request, response, db, object(), actor)
    assert result["revision"] == 2
    assert response.headers["Cache-Control"] == "no-store"
    authorized.assert_awaited_with(ANY, actor, "product-one", write=True, lock=True)
    append.assert_awaited_once_with(db, "tenant-one", "product-one", "item-one", expected_revision=1, value={"fact": "corrected"}, actor_id="owner")
    db.commit.assert_awaited_once()

    access.member_id = "member"
    db.commit.reset_mock()
    append.reset_mock()
    with pytest.raises(HTTPException) as denial:
        await routes.post_correction("product-one", "item-one", request, Response(), db, object(), actor)
    assert denial.value.status_code == 403
    append.assert_not_awaited()
    db.commit.assert_not_awaited()

    view = await routes.get_corrections("product-one", "item-one", Response(), db, object(), actor)
    assert view["revision"] == 2
    read.assert_awaited_once_with(db, "tenant-one", "product-one", "item-one")

    actor.is_admin = True
    await routes.post_correction("product-one", "item-one", request, Response(), db, object(), actor)
    append.assert_awaited_once()
    actor.account_type = "service"
    with pytest.raises(HTTPException) as service_denial:
        await routes.post_correction("product-one", "item-one", request, Response(), db, object(), actor)
    assert service_denial.value.status_code == 403


@pytest.mark.asyncio
async def test_revoked_reader_and_invalid_shapes_fail_closed(routes, monkeypatch):
    monkeypatch.setattr(routes, "require_product_access", AsyncMock(side_effect=HTTPException(404, "Product not found")))
    read = AsyncMock()
    monkeypatch.setattr(routes.corrections, "read", read)
    with pytest.raises(HTTPException) as denial:
        await routes.get_corrections("product-one", "item-one", Response(), object(), object(), SimpleNamespace(org_id="tenant-one"))
    assert denial.value.status_code == 404
    read.assert_not_awaited()
    with pytest.raises(ValueError):
        routes.CorrectionRequest(expected_revision=0, value={"fact": "no"})
    with pytest.raises(ValueError):
        routes.CorrectionRequest(expected_revision=1, value={})


@pytest.mark.parametrize("item_id", ["item-one", "product/source/native/revision", "product/corrections/native/revision"])
def test_qualified_item_correction_routes(routes, monkeypatch, item_id):
    access = SimpleNamespace(product=SimpleNamespace(owner_user_id="owner"), member_id="owner")
    actor = SimpleNamespace(org_id="tenant-one", is_admin=False, account_type="human")
    db = SimpleNamespace(commit=AsyncMock())
    authorized = AsyncMock(return_value=access)
    append = AsyncMock(return_value={"revision": 2})
    read = AsyncMock(return_value={"revision": 2})
    monkeypatch.setattr(routes, "require_product_access", authorized)
    monkeypatch.setattr(routes.corrections, "append", append)
    monkeypatch.setattr(routes.corrections, "read", read)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_agent_context_db] = lambda: db
    app.dependency_overrides[routes.get_db] = lambda: "gateway"
    app.dependency_overrides[routes.get_current_user] = lambda: actor
    path = "/agent-context/products/product-one/items/" + quote(item_id, safe="") + "/corrections"
    with TestClient(app) as client:
        response = client.post(path, json={"expected_revision": 1, "value": {"fact": "corrected"}})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        append.assert_awaited_once_with(db, "tenant-one", "product-one", item_id, expected_revision=1, value={"fact": "corrected"}, actor_id="owner")
        db.commit.assert_awaited_once()
        response = client.get(path)
        assert response.status_code == 200
        read.assert_awaited_once_with(db, "tenant-one", "product-one", item_id)
        access.member_id = "member"
        assert client.post(path, json={"expected_revision": 2, "value": {"fact": "denied"}}).status_code == 403
        assert append.await_count == 1
        authorized.side_effect = HTTPException(404, "Product not found")
        assert client.get(path).status_code == 404
        assert read.await_count == 1
