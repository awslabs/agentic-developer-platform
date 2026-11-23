import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.insights_results import events


def request():
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/engineering-insights/v2/projects/project/events",
            "headers": [(b"authorization", b"Bearer owner")],
            "query_string": b"product_id=product&start=2026-11-01T00:00:00Z&end=2026-11-24T00:00:00Z",
        }
    )


def result():
    return {
        "schema_version": "insights-events/1.0",
        "product_id": "product",
        "project_id": "project",
        "window": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-24T00:00:00Z"},
        "items": [
            {
                "tenant_id": "tenant",
                "product_id": "product",
                "project_id": "project",
                "source_connection_id": "github",
                "source_scope": "42",
                "dependencies": ["github"],
            }
        ],
        "sources": ["github"],
        "event_types": ["story_issue"],
        "next_cursor": None,
    }


@pytest.fixture
def setup(monkeypatch):
    actor = SimpleNamespace(org_id="tenant", account_type="human")
    binding = SimpleNamespace(installation_id="github", credential_id=None, managed_gitlab_product_id=None, native_id="42", status="healthy")
    db = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [binding])))
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_READ_URL", "http://insights-worker.adp-insights.svc.cluster.local:8080/internal/v2/stories")
    scope = AsyncMock()
    monkeypatch.setattr(events, "scoped_product", scope)
    access = AsyncMock(return_value=object())
    monkeypatch.setattr(events, "connection_access", access)
    monkeypatch.setattr(events, "binding_view", lambda binding, _: {"status": binding.status})

    @asynccontextmanager
    async def release(db):
        yield

    monkeypatch.setattr(events, "release_authority", release)
    return SimpleNamespace(actor=actor, db=db, binding=binding, access=access, scope=scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,allowed", [("healthy", True), ("degraded", True), ("revoked", False), ("restricted", False)])
async def test_received_records_keep_current_source_access_separate_from_collection_freshness(setup, status, allowed):
    setup.binding.status = status
    assert await events.event_access(setup.db, setup.actor, "product", "project", result()["items"]) is allowed


@pytest.mark.asyncio
async def test_rejects_foreign_product_and_repository(setup):
    rows = result()["items"]
    rows[0]["product_id"] = "other-product"
    assert not await events.event_access(setup.db, setup.actor, "product", "project", rows)
    rows[0]["product_id"] = "product"
    rows[0]["source_scope"] = "different-repository"
    assert not await events.event_access(setup.db, setup.actor, "product", "project", rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", [False, True])
async def test_forwards_to_private_reader_and_rechecks_before_response(setup, monkeypatch, revoke):
    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            assert url == "http://insights-worker.adp-insights.svc.cluster.local:8080/internal/v2/events"
            assert kwargs["params"]["tenant_id"] == "tenant"
            assert kwargs["headers"] == {"Authorization": "Bearer owner"}
            if revoke:
                setup.access.return_value = None
            return httpx.Response(200, json=result())

    monkeypatch.setattr(events.httpx, "AsyncClient", Client)
    response = await events.read_events("project", request(), setup.db, setup.actor)
    assert response.status_code == (403 if revoke else 200)
    assert response.headers["Cache-Control"] == "no-store"
    if revoke:
        assert "items" not in json.loads(response.body)


@pytest.mark.asyncio
async def test_denied_product_never_queries_storage(setup, monkeypatch):
    setup.scope.side_effect = HTTPException(403)
    monkeypatch.setattr(events.httpx, "AsyncClient", lambda **_: pytest.fail("Unauthorized source read"))
    response = await events.read_events("project", request(), setup.db, setup.actor)
    assert response.status_code == 403
