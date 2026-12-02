"""Discovery verifies provider ownership, defaults and selected refs before UI use."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from src import l5_security_branch as branch
from src.admin.connections.github_client import GitHubAppClient


@pytest.mark.parametrize(
    "drift",
    [
        None,
        "repository",
        "owner",
        "default",
        "ref",
        "sha",
        "redirect",
        "access",
        "selected_deleted",
        "selected_access",
        "default_deleted",
        "selected_default_deleted",
    ],
)
async def test_discovery_includes_verified_default_and_selection_with_narrow_token(monkeypatch, drift):
    calls = []

    def dispatch(request):
        calls.append(request)
        if request.url.path == "/app/installations/456/access_tokens":
            assert json.loads(request.content) == {"repository_ids": [321], "permissions": {"contents": "read", "metadata": "read"}}
            return httpx.Response(201, json={"token": "offline-repository-only", "expires_at": "2099-01-01T00:00:00Z"})
        assert request.method == "GET" and request.headers["authorization"] == "Bearer offline-repository-only"
        if request.url.path == "/repositories/321":
            return httpx.Response(
                200,
                json={
                    "id": 322 if drift == "repository" else 321,
                    "full_name": "example/repository",
                    "owner": {"id": 124 if drift == "owner" else 123, "login": "example"},
                    "default_branch": "HEAD" if drift == "default" else "trunk",
                },
            )
        if request.url.path == "/repos/example/repository/branches":
            assert dict(request.url.params) == {"per_page": "100", "page": "1"}
            rows = [{"name": "feature", "commit": {"sha": "c" * 40}}]
            if drift == "selected_deleted":
                # The branch can disappear after the list response is read.
                rows.append({"name": "release/current", "commit": {"sha": "a" * 40}})
            return httpx.Response(200, json=rows)
        selected = request.url.path.rsplit("/heads/", 1)[1]
        assert selected in {"trunk", "release/current"}
        if selected == "release/current":
            assert request.url.raw_path.endswith(b"heads/release%2Fcurrent")
            if drift == "selected_deleted":
                return httpx.Response(404, json={"message": "Not Found"})
            if drift == "selected_access":
                return httpx.Response(403, json={"message": "refused"})
        if selected == "trunk" and drift in {"default_deleted", "selected_default_deleted"}:
            return httpx.Response(404, json={"message": "Not Found"})
        if drift == "redirect":
            return httpx.Response(302, headers={"Location": "https://another.example/"})
        if drift == "access":
            return httpx.Response(403, json={"message": "refused"})
        return httpx.Response(
            200,
            json={
                "ref": "refs/heads/other" if drift == "ref" else f"refs/heads/{selected}",
                "object": {"type": "commit", "sha": "branch" if drift == "sha" else "b" * 40},
            },
        )

    http = httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(dispatch), follow_redirects=False)
    monkeypatch.setattr("src.admin.connections.service._get_github_app_credentials", lambda: ("123", "offline-key"))
    monkeypatch.setattr("src.knowledge.github_app_service._mint_app_jwt", lambda *args: "offline-app-jwt")
    monkeypatch.setattr(branch, "GitHubAppClient", lambda *args: GitHubAppClient(*args, http_client=http))
    binding = SimpleNamespace(installation_id="mapping", native_id="321", namespace="123")
    mapping = SimpleNamespace(installation_id="456", provider_scope_id="123", installed_by_user_id="owner")
    if drift not in {None, "selected_deleted"}:
        with pytest.raises(HTTPException) as denied:
            await branch.read_branches(binding, mapping, selected="trunk" if drift == "selected_default_deleted" else "release/current")
        assert denied.value.status_code in {403, 409, 503}
        if drift in {"default_deleted", "selected_default_deleted", "selected_access"}:
            assert denied.value.status_code == 403
    else:
        result = await branch.read_branches(binding, mapping, selected="release/current")
        assert result["default_branch"] == "trunk"
        expected = [
            {"name": "feature", "commit_sha": "c" * 40},
            *([] if drift == "selected_deleted" else [{"name": "release/current", "commit_sha": "b" * 40}]),
            {"name": "trunk", "commit_sha": "b" * 40},
        ]
        assert result["branches"] == expected
        assert result["next_page"] is None
    assert all(request.url.host == "api.github.com" for request in calls)
