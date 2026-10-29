"""Native source bytes stay behind scoped, bounded broker reads."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from src.auth.vault_routes import get_secrets_manager
from src.internal.connector_source_broker import jira_auth, jira_boards, provider_page
from src.products.verification import observe_binding
from src.shared.models.vault import ChannelTenantMap, UserCredential
from tests.products.test_collection_jobs import admit
from tests.products.test_collection_jobs import two_sources as shared_sources

two_sources = shared_sources


@pytest.mark.asyncio
async def test_jira_fixed_scope_bytes_and_incomplete_page_denial():
    credential = UserCredential(id="credential", org_id="tenant", provider="jira", service="jira", credential_type="basic_auth", secret_arn="fixture")
    secrets = Mock(
        get_secret=Mock(return_value=json.dumps({"url": "https://fixture.atlassian.net", "email": "fixture@example.test", "token": "fixture-only"}))
    )
    binding = SimpleNamespace(provider="jira", native_id="91", namespace="https://fixture.atlassian.net")
    payload = b'{ "startAt":0,"total":1,"issues":[{"id":"7"}] }'
    seen = []

    def transport(request):
        seen.append(request)
        assert str(request.url).startswith("https://fixture.atlassian.net/rest/agile/1.0/board/91/issue?")
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        result = await provider_page(binding, credential, secrets, "issue", 1, 100, client=client)
        assert base64.b64decode(result["payload"]) == payload
        assert result["complete"] is True and result["private"] is False
        payload = b'{"startAt":0,"total":200,"issues":[{"id":"7"}]}'
        with pytest.raises(HTTPException):
            await provider_page(binding, credential, secrets, "issue", 1, 100, client=client)
        binding.namespace = "https://other.atlassian.net"
        with pytest.raises(HTTPException):
            await provider_page(binding, credential, secrets, "issue", 1, 100, client=client)
    assert len(seen) == 2
    for endpoint in (
        "http://fixture.atlassian.net",
        "https://127.0.0.1",
        "https://fixture.atlassian.net.evil.test",
        "https://fixture.atlassian.net/path",
    ):
        secrets.get_secret.return_value = json.dumps({"url": endpoint, "email": "fixture@example.test", "token": "fixture-only"})
        with pytest.raises(HTTPException) as failure:
            await jira_auth(credential, secrets)
        assert "fixture-only" not in str(failure.value.detail)


@pytest.mark.asyncio
async def test_jira_enumeration_and_verification_use_native_board(monkeypatch):
    credential = UserCredential(id="credential", org_id="tenant", provider="jira", service="jira", credential_type="basic_auth", secret_arn="fixture")
    secrets = Mock(
        get_secret=Mock(return_value=json.dumps({"url": "https://fixture.atlassian.net", "email": "fixture@example.test", "token": "fixture-only"}))
    )
    native = {"id": 91, "name": "Board"}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"values": [native], "isLast": True, "startAt": 0}))
    ) as client:
        rows, cursor, coverage = await jira_boards(credential, secrets, client=client)
    assert (rows[0]["native_id"], cursor, coverage) == ("91", None, "complete")
    observed = AsyncMock(return_value=(rows, None, "complete"))
    monkeypatch.setattr("src.internal.connector_source_broker.jira_boards", observed)
    binding = SimpleNamespace(
        provider="jira", kind="tracker", credential_id=credential.id, tenant_id="tenant", native_id="91", namespace="https://fixture.atlassian.net"
    )
    result = await observe_binding(binding, credential)
    assert result["status"] == "healthy" and result["observed"]["source_revision"] == rows[0]["source_revision"]
    credential.org_id = "foreign-tenant"
    assert (await observe_binding(binding, credential))["status"] != "healthy"
    assert observed.await_count == 1


@pytest.mark.asyncio
async def test_github_installation_identity_and_redirect_denial():
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27")
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value={"id": 42, "owner": {"id": 27}, "private": False}),
        get_installation_token=AsyncMock(return_value="fixture-only"),
    )
    payload = b'[ {"id":7} ]'
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload))) as client:
        result = await provider_page(binding, connection, None, "issue", 1, 100, client=client, github_client=github)
        assert base64.b64decode(result["payload"]) == payload and result["complete"] is True
        github.get_installation_repository.return_value["owner"]["id"] = 99
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "issue", 1, 100, client=client, github_client=github)
    github.get_installation_repository.return_value["owner"]["id"] = 27
    github.get_installation_repository.side_effect = [
        {"id": 42, "owner": {"id": 27}, "private": False},
        {"id": 42, "owner": {"id": 27}, "private": True},
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload))) as client:
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "issue", 1, 100, client=client, github_client=github)
    github.get_installation_repository.side_effect = None
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(302, headers={"location": "https://evil.test"}))
    ) as client:
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "issue", 1, 100, client=client, github_client=github)


@pytest.mark.asyncio
async def test_broker_read_budget_and_current_authority(test_client, db_session, app, two_sources, monkeypatch):
    _, _, claim = await admit(test_client, two_sources)
    resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=claim["contexts"][0])
    assert resolved.status_code == 201, resolved.text
    handle = resolved.json()["handle"]
    native = b'{ "id":42 }'
    provider = AsyncMock(return_value={"payload": base64.b64encode(native).decode(), "complete": True, "private": False})
    monkeypatch.setattr("src.internal.connector_source_broker.provider_page", provider)
    app.dependency_overrides[get_secrets_manager] = lambda: None
    path = f"/internal/v1/connector-contexts/{handle}/page?kind=issue&page=1&limit=100"
    for _ in range(5):
        response = await test_client.get(path)
        assert response.status_code == 200, response.text
        assert base64.b64decode(response.json()["payload"]) == native
    exhausted = await test_client.get(path)
    assert exhausted.status_code == 409 and provider.await_count == 5
