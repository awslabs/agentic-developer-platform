"""Provider environment metadata is normalized without importing execution authority."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.products import environment_discovery as discovery


def test_normalized_provider_metadata_keeps_tier_explicit_and_drops_unsafe_urls():
    github = discovery.normalize("github", [{"id": 7, "name": "production", "html_url": "https://github.com/example/repo/settings"}])[0]
    gitlab = discovery.normalize("gitlab", [{"id": 7, "name": "live", "tier": "production", "external_url": "https://app.example.com"}])[0]
    assert github["native_id"] == gitlab["native_id"] == "7"
    assert github["suggested_class"] is None and github["url"] == ""
    assert gitlab["suggested_class"] == "production" and gitlab["url"] == "https://app.example.com/"
    assert discovery.normalize("gitlab", [{"id": 8, "name": "test", "external_url": "javascript:alert(1)"}])[0]["url"] == ""
    with pytest.raises(HTTPException):
        discovery.normalize("github", [{"id": 7, "name": "a"}, {"id": 7, "name": "b"}])


@pytest.mark.asyncio
async def test_github_reads_only_authorized_repository_and_paginates(monkeypatch):
    calls = []

    class Client:
        def __init__(self, *args):
            pass

        async def get_installation(self, installation):
            return {"id": 1, "account": {"id": 2, "login": "example"}}

        async def get_installation_repository(self, installation, repository):
            return {"id": repository, "owner": {"id": 2, "login": "example"}, "name": "web"}

        async def installation_request(self, installation, method, path):
            calls.append((installation, method, path))
            return {"total_count": 101, "environments": [{"id": 7, "name": "production"}]}

        async def aclose(self):
            calls.append("closed")

    monkeypatch.setattr("src.admin.connections.service._get_github_app_credentials", lambda: ("app", "key"))
    monkeypatch.setattr("src.product_onboarding.source_discovery.GitHubAppClient", Client)
    connection = SimpleNamespace(installation_id="1", provider_scope_id="2")
    rows, cursor = await discovery.github(connection, "42", 1)
    assert rows[0]["name"] == "production" and cursor == "2"
    assert calls == [(1, "GET", "/repos/example/web/environments?per_page=100&page=1"), "closed"]
    connection.provider_scope_id = "other"
    with pytest.raises(HTTPException):
        await discovery.github(connection, "42", 1)
    assert len([item for item in calls if isinstance(item, tuple)]) == 1


@pytest.mark.asyncio
async def test_gitlab_checks_repository_identity_before_environment_read(monkeypatch):
    calls = []

    @asynccontextmanager
    async def client(*args):
        yield object(), "https://gitlab.example.com/api/v4", {}

    async def response(client, method, path, **kwargs):
        calls.append(path)
        if path.endswith("/environments"):
            return [{"id": 7, "name": "prod", "tier": "production"}], {"X-Next-Page": ["2"]}
        return {"id": 42, "namespace": {"id": 3, "kind": "group"}, "path_with_namespace": "team/api"}, {}

    monkeypatch.setattr(discovery, "gitlab_client", client)
    monkeypatch.setattr("src.gitlab.managed_source.response_json", response)
    binding = SimpleNamespace(native_id="42", namespace="3")
    rows, cursor = await discovery.gitlab(None, None, binding, object(), None, 1)
    assert rows[0]["suggested_class"] == "production" and cursor == "2"
    binding.namespace = "another-group"
    with pytest.raises(HTTPException):
        await discovery.gitlab(None, None, binding, object(), None, 1)
    assert sum(path.endswith("/environments") for path in calls) == 1
