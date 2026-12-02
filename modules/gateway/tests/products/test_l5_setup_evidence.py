"""Read only bounded configuration at the selected repository's immutable head."""

import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.l5_setup_evidence import github_evidence


def blob(path, content):
    data = content.encode()
    return {
        "path": path,
        "type": "file",
        "size": len(data),
        "encoding": "base64",
        "content": base64.b64encode(data).decode(),
        "sha": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest(),
    }


async def test_github_reads_selected_branch_then_pins_every_file_and_prioritizes_release(monkeypatch):
    calls = []
    sha = "a" * 40
    # The real platform has hundreds of workflows; the bounded reader must be
    # able to inspect the directory without sending all files to the model.
    listing = [{"path": f".github/workflows/utility-{n:03d}.yml", "type": "file", "size": 20} for n in range(201)]
    listing += [{"path": ".github/workflows/release.yml", "type": "file", "size": 20}]

    def read(request):
        calls.append(request)
        if "/branches/" in request.url.path:
            return httpx.Response(200, json={"commit": {"sha": sha}})
        assert request.url.params["ref"] == sha
        if request.url.path.endswith("/.github/workflows"):
            return httpx.Response(200, json=listing)
        if request.url.path.endswith("/release.yml"):
            return httpx.Response(200, json=blob(".github/workflows/release.yml", "name: Release\non: push"))
        return httpx.Response(404)

    client = SimpleNamespace(
        _http_client=httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(read)),
        get_installation_repository=AsyncMock(return_value={"id": 35, "owner": {"id": 27}, "full_name": "example/app", "default_branch": "main"}),
        get_installation_token=AsyncMock(return_value="fixture-token"),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr("src.admin.connections.github_client.GitHubAppClient", lambda *_: client)
    monkeypatch.setattr("src.admin.connections.service._get_github_app_credentials", lambda: ("17", "fixture-key"))
    result = await github_evidence(
        SimpleNamespace(native_id="35", namespace="27", desired={}), SimpleNamespace(installation_id="17", provider_scope_id="27"), "release/v2"
    )
    assert calls[0].url.path.endswith("/branches/release/v2")
    assert result[0]["value"]["branch"] == "release/v2"
    assert result[0]["value"]["head_revision"] == sha
    assert any(item["id"] == "file:.github/workflows/release.yml" for item in result)
    assert result[-1]["value"]["complete"] is False
    assert all(request.method == "GET" for request in calls)
    assert "fixture-token" not in str(result)
    client.aclose.assert_awaited_once()
    await client._http_client.aclose()


async def test_transferred_repository_is_refused_before_content_or_token_read(monkeypatch):
    client = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value={"id": 35, "owner": {"id": 99}, "full_name": "other/app"}),
        get_installation_token=AsyncMock(),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr("src.admin.connections.github_client.GitHubAppClient", lambda *_: client)
    monkeypatch.setattr("src.admin.connections.service._get_github_app_credentials", lambda: ("17", "fixture-key"))
    with pytest.raises(HTTPException) as denied:
        await github_evidence(SimpleNamespace(native_id="35", namespace="27"), SimpleNamespace(installation_id="17", provider_scope_id="27"), "main")
    assert denied.value.status_code == 403
    client.get_installation_token.assert_not_awaited()
    client.aclose.assert_awaited_once()
