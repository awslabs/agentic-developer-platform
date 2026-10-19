"""Reconnect requires a fresh explicit consent attempt and preserves old authority on failure."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from src.internal import jira_provider
from src.shared.models.vault import OAuthConnectionAttempt, OAuthConnectionBinding, UserCredential
from tests.auth import test_connections_routes as connection_fixtures

api = connection_fixtures.api
session = connection_fixtures.session


@pytest.mark.asyncio
async def test_jira_reconnect_upgrades_legacy_grant_only_after_verified_consent(api, session):
    client, _, identity = api
    pointer = UserCredential(
        id="00000000-0000-4000-8000-000000000009",
        org_id="org-acme",
        user_id="user-alice",
        service="jira",
        provider="agentcore-identity",
        credential_type="oauth_token",
        label="Original connection",
        secret_arn="agentcore-identity:adp-tools-dev-oauth-user:atlassian",
        agent_consent=True,
        scopes={"oauth_scopes": ["read:jira-work"]},
    )
    session.add(pointer)
    await session.commit()
    assert client.post("/auth/connections/oauth/atlassian/start").status_code == 409
    started = client.post("/auth/connections/oauth/atlassian/start", json={"reconnect": True}).json()
    assert pointer.scopes == {"oauth_scopes": ["read:jira-work"]}
    assert identity.get_resource_oauth2_token.call_args.kwargs["scopes"] == ["read:jira-work", "read:me", "offline_access"]
    result = client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]})
    assert result.status_code == 201, result.text
    assert result.json()["id"] == pointer.id and pointer.label == "Original connection"
    assert pointer.scopes == {"oauth_scopes": ["read:jira-work", "read:me", "offline_access"]}
    binding = await session.get(OAuthConnectionBinding, pointer.id)
    assert binding.provider_account_id == "fixture-account"
    assert binding.observed_resources == [{"cloud_id": "00000000-0000-4000-8000-000000000001", "scopes": ["read:jira-work"]}]
    assert "offline_access" not in binding.observed_scopes


@pytest.mark.asyncio
async def test_revocation_during_reconnect_prevents_completion_and_token_exchange(api, session):
    client, _, identity = api
    first = client.post("/auth/connections/oauth/atlassian/start").json()
    assert client.post("/auth/connections/oauth/return", json={"state": first["state"], "session_uri": first["session_uri"]}).status_code == 201
    pointer = (await session.scalars(select(UserCredential))).one()
    second = client.post("/auth/connections/oauth/atlassian/start", json={"reconnect": True}).json()
    pointer.agent_consent = False
    await session.commit()
    identity.complete_resource_token_auth.reset_mock()
    response = client.post("/auth/connections/oauth/return", json={"state": second["state"], "session_uri": second["session_uri"]})
    assert response.status_code == 409 and response.json()["detail"]["error"] == "connection_changed"
    identity.complete_resource_token_auth.assert_not_called()
    assert pointer.agent_consent is False


@pytest.mark.asyncio
async def test_old_consent_without_identity_scope_cannot_be_completed(api, session):
    client, _, identity = api
    started = client.post("/auth/connections/oauth/atlassian/start").json()
    attempt = (await session.scalars(select(OAuthConnectionAttempt))).one()
    attempt.requested_scopes = ["read:jira-work"]
    await session.commit()
    result = client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]})
    assert result.status_code == 403 and result.json()["detail"]["error"] == "reconnect_required"
    identity.complete_resource_token_auth.assert_not_called()
    assert list(await session.scalars(select(UserCredential))) == []


@pytest.mark.asyncio
async def test_site_membership_cannot_substitute_for_user_identity(api, session, monkeypatch):
    client, _, _ = api
    monkeypatch.setattr(jira_provider, "observe_jira_user", AsyncMock(side_effect=HTTPException(403, "identity refused")))
    started = client.post("/auth/connections/oauth/atlassian/start").json()
    result = client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]})
    assert result.status_code == 403
    jira_provider.observe_jira_sites.assert_not_awaited()
    assert list(await session.scalars(select(UserCredential))) == []
    assert list(await session.scalars(select(OAuthConnectionBinding))) == []


@pytest.mark.asyncio
async def test_failed_reconnect_preserves_previous_binding(api, session, monkeypatch):
    client, _, _ = api
    started = client.post("/auth/connections/oauth/atlassian/start").json()
    result = client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]})
    binding = await session.get(OAuthConnectionBinding, result.json()["id"])
    revision = binding.revision
    second = client.post("/auth/connections/oauth/atlassian/start", json={"reconnect": True}).json()
    monkeypatch.setattr(jira_provider, "observe_jira_user", AsyncMock(return_value=jira_provider.JiraUserObservation("other-account")))
    refused = client.post("/auth/connections/oauth/return", json={"state": second["state"], "session_uri": second["session_uri"]})
    assert refused.status_code == 403 and refused.json()["detail"]["error"] == "atlassian_account_changed"
    assert binding.provider_account_id == "fixture-account" and binding.revision == revision


@pytest.mark.asyncio
async def test_slack_reconnect_preserves_write_scope_without_starting_unavailable_flow(api, session, monkeypatch):
    client, _, identity = api
    monkeypatch.delenv("ADP_TOOLS_SLACK_MEDIATOR_ENABLED", raising=False)
    pointer = UserCredential(
        id="00000000-0000-4000-8000-000000000009",
        org_id="org-acme",
        user_id="user-alice",
        service="slack",
        provider="agentcore-identity",
        credential_type="oauth_token",
        label="Retained Slack account",
        secret_arn="agentcore-identity:adp-tools-dev-oauth-user:slack",
        agent_consent=True,
        scopes={"oauth_scopes": ["users:read", "chat:write"]},
    )
    session.add(pointer)
    await session.commit()
    response = client.post("/auth/connections/oauth/slack/start", json={"reconnect": True})
    assert response.status_code == 503
    identity.get_resource_oauth2_token.assert_not_called()
    assert list(await session.scalars(select(OAuthConnectionAttempt))) == []
    assert pointer.scopes == {"oauth_scopes": ["users:read", "chat:write"]}
