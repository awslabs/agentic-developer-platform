"""Saved consent can refresh labels, without granting or replacing authority."""

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.auth import atlassian_mcp_routes as routes
from src.internal.github_oauth import credential_digest
from src.internal.tool_adapter_metadata import refresh_scopes
from src.shared.identity.atlassian_readiness import observation_digest, verified_connection
from src.shared.identity.oauth_setup import get_oauth_setup
from src.shared.models.vault import OAuthConnectionAttempt, OAuthConnectionBinding, UserCredential
from tests.auth import test_connections_routes as fixtures

api = fixtures.api
session = fixtures.session
CONFIG = "a" * 64
PROOF = "b" * 64


@pytest.fixture
async def saved(api, session, monkeypatch):
    client, app, identity = api
    setup = SimpleNamespace(settings=SimpleNamespace(atlassian_metadata_sha256=CONFIG), atlassian_mcp_status=lambda **kw: {"status": "ready"})
    app.dependency_overrides[get_oauth_setup] = lambda: setup
    monkeypatch.setattr(routes, "read_tenant_policy_observation", AsyncMock(return_value="allowed"))
    monkeypatch.setattr(routes, "observation_settings", lambda: (None, None, None, {"source_revision": "c" * 40}))
    credential = UserCredential(
        id="credential-alice",
        org_id="org-acme",
        user_id="user-alice",
        service="atlassian-mcp",
        credential_type="oauth_token",
        provider="agentcore-identity",
        label="Atlassian MCP OAuth",
        secret_arn="agentcore-identity:fixture",
        scopes={"oauth_scopes": list(routes.WRITE_SCOPES)},
        strict=True,
        agent_consent=True,
    )
    session.add(credential)
    await session.flush()
    now = datetime.now(UTC)
    binding = OAuthConnectionBinding(
        credential_id=credential.id,
        org_id="org-acme",
        user_id="user-alice",
        provider="atlassian-mcp",
        revision="revision-one",
        credential_digest=credential_digest(credential),
        provider_account_id="provider-alice",
        observed_scopes=list(routes.WRITE_SCOPES),
        observed_resources=[{"site_id": "site-one", "scopes": list(routes.WRITE_SCOPES)}],
        selected_site_id="site-one",
        verified_at=now - timedelta(days=2),
    )
    attempt = OAuthConnectionAttempt(
        state_digest=PROOF,
        org_id="org-acme",
        user_id="user-alice",
        provider="atlassian-mcp",
        session_uri="historical-session",
        requested_scopes=list(routes.WRITE_SCOPES),
        expires_at=now - timedelta(days=1),
        identity_completed_at=now - timedelta(days=2),
        consumed_at=now - timedelta(days=2),
        connection_snapshot={
            "config_revision": CONFIG,
            "completed_connection": {"id": credential.id, "revision": binding.revision},
            "provider_observation_sha256": observation_digest(binding),
        },
    )
    session.add_all([binding, attempt])
    await session.commit()
    observed = SimpleNamespace(
        attempt_id=PROOF,
        config_revision=CONFIG,
        purpose="connection_observe",
        provider_user_id="provider-alice",
        sites=(SimpleNamespace(site_id="site-one", display_name="Engineering", display_url="https://engineering.atlassian.net"),),
    )
    observer = AsyncMock(return_value=observed)
    monkeypatch.setattr(routes, "observe_connection", observer)
    return client, app, identity, credential, binding, attempt, observer


@pytest.mark.asyncio
async def test_refresh_expired_completed_consent_preserves_authority_and_identity_session(saved, session):
    client, _, identity, credential, binding, attempt, observer = saved
    before = (observation_digest(binding), credential_digest(credential), copy.deepcopy(attempt.connection_snapshot))
    response = client.post("/auth/connections/atlassian-mcp/refresh", json={"connection_revision": "revision-one"})
    assert response.status_code == 200, response.text
    assert response.json()["site_details"] == [{"id": "site-one", "name": "Engineering", "url": "https://engineering.atlassian.net"}]
    assert binding.revision == "revision-one" and binding.selected_site_id == "site-one"
    await session.refresh(attempt)
    assert before == (observation_digest(binding), credential_digest(credential), attempt.connection_snapshot)
    assert await verified_connection(session, credential=credential, binding=binding, config_revision=CONFIG)
    status = client.get("/auth/connections/atlassian-mcp/status").json()
    assert status["status"] == "ready" and status["connection"]["jira_write_consent"] is True
    assert status["connection"]["site_details"] == response.json()["site_details"]
    assert observer.call_args.kwargs["metadata_refresh"] == {"connection_id": credential.id, "binding_revision": "revision-one"}
    identity.get_resource_oauth2_token.assert_not_called()
    identity.complete_resource_token_auth.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["revision", "owner", "consent", "evidence", "configuration"])
async def test_refresh_requires_current_owner_and_verified_grant(saved, session, changed):
    client, app, _, credential, binding, attempt, observer = saved
    if changed == "revision":
        binding.revision = "revision-two"
    elif changed == "owner":
        app.dependency_overrides[fixtures.get_current_user_context] = lambda: fixtures.caller(user_id="user-bob")
    elif changed == "consent":
        credential.agent_consent = False
    elif changed == "evidence":
        attempt.superseded_at = datetime.now(UTC)
    else:
        attempt.connection_snapshot = {**attempt.connection_snapshot, "config_revision": "d" * 64}
    await session.commit()
    response = client.post("/auth/connections/atlassian-mcp/refresh", json={"connection_revision": "revision-one"})
    assert response.status_code == 409, response.text
    observer.assert_not_awaited()
    assert binding.display_metadata is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["provider", "subject", "no_names", "reconnect", "release"])
async def test_failed_or_racing_refresh_does_not_overwrite_metadata(saved, session, monkeypatch, failure):
    client, _, _, _, binding, _, observer = saved
    binding.display_metadata = {"revision": "revision-one", "sites": {"site-one": {"name": "Saved", "url": None}}}
    await session.commit()
    before = copy.deepcopy(binding.display_metadata)
    observed = observer.return_value

    async def observe(**kwargs):
        if failure == "provider":
            raise HTTPException(503, detail={"error": "adapter_unavailable"})
        if failure == "subject":
            observed.provider_user_id = "someone-else"
        if failure == "no_names":
            observed.sites[0].display_name = None
            observed.sites[0].display_url = None
        if failure == "reconnect":
            binding.revision = "revision-two"
            await session.commit()
        if failure == "release":
            monkeypatch.setattr(routes, "observation_settings", lambda: (None, None, None, {"source_revision": "e" * 40}))
        return observed

    observer.side_effect = observe
    response = client.post("/auth/connections/atlassian-mcp/refresh", json={"connection_revision": "revision-one"})
    assert response.status_code in (403, 409, 503), response.text
    assert binding.display_metadata == before


@pytest.mark.asyncio
async def test_adapter_refresh_uses_exact_original_scope_lookup_and_consumed_proof(saved, session):
    _, _, _, credential, binding, attempt, _ = saved
    claims = {
        "user_id": "user-alice",
        "tenant_id": "org-acme",
        "config_revision": CONFIG,
        "metadata_refresh": {"connection_id": credential.id, "binding_revision": binding.revision},
    }
    assert await refresh_scopes(session, claims=claims, attempt=attempt, config_revision=CONFIG) == list(routes.WRITE_SCOPES)
    for changes in ({"connection_id": "other"}, {"binding_revision": "other"}, {"extra": "unexpected"}):
        with pytest.raises(HTTPException):
            await refresh_scopes(
                session, claims={**claims, "metadata_refresh": {**claims["metadata_refresh"], **changes}}, attempt=attempt, config_revision=CONFIG
            )
    attempt.requested_scopes = list(routes.SCOPES)
    with pytest.raises(HTTPException):
        await refresh_scopes(session, claims=claims, attempt=attempt, config_revision=CONFIG)
