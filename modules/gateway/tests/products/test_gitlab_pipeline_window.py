"""A saved pipeline window must be applied before provider offset pagination."""

import base64
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.gitlab.managed_source import ManagedGitlabConnection
from src.internal.connector_source_broker import gitlab_collection_page, native_gitlab_collection_page


@pytest.fixture(params=["managed", "credential"])
def pipeline_source(request, monkeypatch):
    repository = {
        "id": 5,
        "namespace": {"id": 48, "kind": "group"},
        "path_with_namespace": "example/team/repository",
        "visibility": "private",
    }
    connection = ManagedGitlabConnection("product", "tenant", "https://gitlab.example", 48, "example/team", "digest", "owner", 1)
    binding = SimpleNamespace(
        provider="gitlab",
        kind="repository",
        native_id="5",
        namespace="48",
        tenant_id="tenant",
        managed_gitlab_product_id="product",
        credential_id="credential",
        observed={"credential_version": "version"},
    )
    credential = SimpleNamespace(id="credential", org_id="tenant", secret_arn="fixture")
    secrets = Mock(current_version_id=Mock(return_value="version"))
    monkeypatch.setattr(
        "src.product_onboarding.expanded_provider.material",
        AsyncMock(return_value=("https://gitlab.example/api/v4", "fixture-token", "version")),
    )
    rows = [{"id": i, "project_id": 5, "sha": str(i) * 40, "status": "success", "updated_at": "2025-12-31T00:00:00Z"} for i in (4, 3, 2, 1)]
    queries = []

    def provider(req):
        if req.url.path.endswith("/pipelines"):
            query = dict(req.url.params)
            queries.append(query)
            selected = [row for row in rows if not query.get("updated_before") or row["updated_at"] <= query["updated_before"]]
            page, limit = int(query["page"]), int(query["per_page"])
            return httpx.Response(
                200,
                json=selected[(page - 1) * limit : page * limit],
                headers={"X-Page": str(page), "X-Per-Page": str(limit), "X-Next-Page": str(page + 1) if page * limit < len(selected) else ""},
            )
        if "/pipelines/" in req.url.path:
            return httpx.Response(200, json=next(row for row in rows if row["id"] == int(req.url.path.rsplit("/", 1)[1])))
        return httpx.Response(200, json=repository)

    async def collect(kind, page, window):
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            if request.param == "credential":
                return await gitlab_collection_page(binding, credential, secrets, kind, page, 2, client=client, window=window)

            @asynccontextmanager
            async def oauth(_connection):
                yield client, {"Authorization": "Bearer fixture-token"}

            monkeypatch.setattr("src.gitlab.managed_source.native_oauth", oauth)
            return await native_gitlab_collection_page(binding, connection, kind, page, 2, window=window)

    return collect, rows, queries


@pytest.mark.asyncio
async def test_saved_upper_bound_prevents_new_pipeline_from_shifting_continuation(pipeline_source):
    collect, rows, queries = pipeline_source
    window = {"cutoff": "2026-01-01T00:00:00Z", "until": "2026-01-02T00:00:00Z"}
    first = await collect("pipeline_detail", 1, window)
    rows.insert(0, {"id": 5, "project_id": 5, "sha": "5" * 40, "status": "running", "updated_at": "2026-01-03T00:00:00Z"})
    second = await collect("pipeline_detail", 2, window)
    ids = [row["id"] for page in (first, second) for row in json.loads(base64.b64decode(page["payload"]))]
    assert ids == [4, 3, 2, 1]
    assert not first["complete"] and second["complete"]
    assert all(query["updated_before"] == window["until"] and "updated_after" not in query for query in queries)
    assert window == {"cutoff": "2026-01-01T00:00:00Z", "until": "2026-01-02T00:00:00Z"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,window", [("pipeline", {"until": "2026-01-02T00:00:00Z"}), ("pipeline_detail", None)])
async def test_unwindowed_and_summary_reads_keep_existing_listing(pipeline_source, kind, window):
    collect, rows, queries = pipeline_source
    rows.insert(0, {"id": 5, "project_id": 5, "sha": "5" * 40, "status": "running", "updated_at": "2026-01-03T00:00:00Z"})
    result = await collect(kind, 1, window)
    assert [row["id"] for row in json.loads(base64.b64decode(result["payload"]))] == [5, 4]
    assert "updated_before" not in queries[0] and "updated_after" not in queries[0]
