import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest
from starlette.requests import Request

from src.insights_results import dora

PARAMS = {
    "product_id": "product",
    "source_connection_id": "connection",
    "source_system": "github",
    "source_scope": "42",
    "environment": "production",
    "start": "2026-11-01T00:00:00Z",
    "end": "2026-11-10T00:00:00Z",
}


def request(params=None):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/engineering-insights/v2/projects/project/dora",
            "headers": [(b"authorization", b"Bearer owner")],
            "query_string": urlencode(params or PARAMS).encode(),
        }
    )


@pytest.fixture
def setup(monkeypatch):
    actor = SimpleNamespace(org_id="tenant", account_type="human")
    access = AsyncMock(return_value=True)
    monkeypatch.setattr(dora, "event_access", access)
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_READ_URL", "http://insights-worker.adp-insights.svc.cluster.local:8080/internal/v2/stories")

    @asynccontextmanager
    async def release(db):
        yield

    monkeypatch.setattr(dora, "release_authority", release)
    body = {
        "schema_version": "dora-report/1.0",
        "product_id": "product",
        "project_id": "project",
        "subject_ref": {key: PARAMS[key] for key in ("source_connection_id", "source_system", "source_scope")},
        "window": {key: PARAMS[key] for key in ("start", "end")},
        "environment": "production",
        "metrics": {key: {"value": None} for key in dora.METRICS},
        "evidence": [],
    }

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **kwargs):
            assert url == "http://insights-worker.adp-insights.svc.cluster.local:8080/internal/v2/dora"
            assert kwargs["params"] == PARAMS | {"tenant_id": "tenant", "project_id": "project"}
            return httpx.Response(200, json=body)

    monkeypatch.setattr(dora.httpx, "AsyncClient", Client)
    return SimpleNamespace(actor=actor, access=access, body=body)


@pytest.mark.asyncio
async def test_scoped_reader_rechecks_before_returning_measurements(setup):
    response = await dora.read_dora("project", request(), object(), setup.actor)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert setup.access.await_count == 2


@pytest.mark.asyncio
async def test_revocation_during_read_returns_no_metrics(setup):
    setup.access.side_effect = [True, False]
    response = await dora.read_dora("project", request(), object(), setup.actor)
    assert response.status_code == 403
    assert "metrics" not in json.loads(response.body)


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("product_id", "foreign"), ("project_id", "foreign"), ("environment", "staging")])
async def test_worker_scope_mismatch_is_rejected(setup, field, value):
    setup.body[field] = value
    assert (await dora.read_dora("project", request(), object(), setup.actor)).status_code == 503


@pytest.mark.asyncio
async def test_invalid_provider_or_time_window_is_rejected_before_read(setup):
    for params in (PARAMS | {"source_system": "jira"}, PARAMS | {"start": "2025-01-01T00:00:00Z"}):
        assert (await dora.read_dora("project", request(params), object(), setup.actor)).status_code == 422
    setup.access.assert_not_called()
