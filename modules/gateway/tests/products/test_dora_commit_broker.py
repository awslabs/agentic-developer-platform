"""Real GitHub transport retains a separately fetched, repository-bound commit."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.internal.connector_source_broker import provider_page
from src.shared.models.vault import ChannelTenantMap


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "foreign_sha", "foreign_repository", "permission_denied"])
async def test_deployment_commit_read_preserves_native_bytes_and_rejects_foreign_or_denied(failure):
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    repo = {"id": 42, "owner": {"id": 27, "login": "example-org"}, "name": "example-repo", "full_name": "example-org/example-repo", "private": True}
    github = SimpleNamespace(get_installation_repository=AsyncMock(return_value=repo), get_installation_token=AsyncMock(return_value="fixture-only"))
    url = "https://api.github.com/repos/example-org/example-repo"
    sha = "a" * 40
    commit = {
        "sha": "b" * 40 if failure == "foreign_sha" else sha,
        "url": url + "/commits/" + sha,
        "commit": {"committer": {"date": "2026-10-01T00:00:00Z"}},
    }
    if failure == "foreign_repository":
        commit["url"] = "https://api.github.com/repos/other/repo/commits/" + sha
    raw = json.dumps(commit, indent=2).encode()
    seen = []

    def provider(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/commits/" + sha):
            return httpx.Response(403 if failure == "permission_denied" else 200, content=raw)
        if request.url.path.endswith("/statuses"):
            return httpx.Response(
                200, json=[{"id": 2, "deployment_url": url + "/deployments/1", "state": "success", "created_at": "2026-10-02T00:00:00Z"}]
            )
        assert request.url.path.endswith("/deployments/1")
        return httpx.Response(200, json={"id": 1, "repository_url": url, "sha": sha})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        if failure:
            with pytest.raises(HTTPException):
                await provider_page(binding, connection, None, "deployment_status", 1, 10, client=client, github_client=github, deployment_id="1")
        else:
            result = await provider_page(
                binding, connection, None, "deployment_status", 1, 10, client=client, github_client=github, deployment_id="1"
            )
            assert base64.b64decode(result["commit"]) == raw
            assert result["source_native_id"] == "42"
            assert github.get_installation_repository.await_count == 2
    assert len(seen) == 3
