"""Identity consent is bound to a signed-in ADP owner, not a caller-supplied ID."""

import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.admin.connections import oauth_apps
from src.auth import atlassian_mcp_routes, connections_routes
from src.auth.dependencies import get_current_user
from src.auth.middleware import get_current_user_context
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.base import Base
from src.shared.models.organization import Department, Organization, Team, User
from src.shared.models.vault import OAuthConnectionAttempt, OAuthConnectionBinding, UserCredential
from src.shared.schemas.auth import TokenContext


def caller(user_id="user-alice", org_id="org-acme", account_type="human"):
    return TokenContext(
        user_id=user_id,
        org_id=org_id,
        team_id="team-eng",
        department_id="dept-eng",
        account_type=account_type,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(
            Organization(
                id="org-acme", name="Acme Corp", aws_accounts=[], role_mappings={}, settings={}, github_installation_ids=[], cognito_client_ids=[]
            )
        )
        db.add(Department(id="dept-eng", org_id="org-acme", name="Engineering"))
        db.add(Team(id="team-eng", org_id="org-acme", department_id="dept-eng", name="Eng Team"))
        db.add(User(id="user-alice", org_id="org-acme", team_id="team-eng", email="alice@example.com"))
        db.add(User(id="user-bob", org_id="org-acme", team_id="team-eng", email="bob@example.com"))
        await db.commit()
        yield db
    await engine.dispose()


@pytest.fixture
def api(session, monkeypatch):
    monkeypatch.setattr(
        connections_routes,
        "get_settings",
        lambda: SimpleNamespace(
            oauth_workload_name="adp-tools-dev-oauth-user", oauth_return_url="https://example.com/api/auth/connections/oauth/return"
        ),
    )
    from src.internal import credential_routes, github_oauth, jira_provider

    monkeypatch.setattr(credential_routes, "_identity_access_token", AsyncMock(return_value="synthetic-owner-token"))
    monkeypatch.setattr(
        github_oauth, "observe_github_user", AsyncMock(return_value=github_oauth.GithubObservation("213", ("read:user",), {"id": 213}))
    )
    monkeypatch.setattr(jira_provider, "observe_jira_user", AsyncMock(return_value=jira_provider.JiraUserObservation("fixture-account")))
    monkeypatch.setattr(
        jira_provider,
        "observe_jira_sites",
        AsyncMock(return_value=(jira_provider.JiraSiteObservation("00000000-0000-4000-8000-000000000001", ("read:jira-work",)),)),
    )
    identity = MagicMock()
    identity.get_workload_access_token_for_user_id.return_value = {"workloadAccessToken": "private-workload-token"}
    identity.get_resource_oauth2_token.return_value = {"authorizationUrl": "https://jira.example.com/authorize", "sessionUri": "opaque-session"}
    app = FastAPI()
    app.include_router(connections_routes.router)
    app.include_router(atlassian_mcp_routes.router)

    async def db_override():
        yield session

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user_context] = lambda: caller()
    app.dependency_overrides[connections_routes.get_identity_client] = lambda: identity
    return TestClient(app, raise_server_exceptions=False), app, identity


@pytest.mark.asyncio
async def test_atlassian_mcp_status_requires_current_human_and_never_changes_setup(api):
    from src.shared.identity.oauth_setup import get_oauth_setup

    client, app, _ = api
    setup = MagicMock()
    app.dependency_overrides[get_oauth_setup] = lambda: setup
    for status in (
        {"status": "setup_required", "owner": "platform_admin", "action": "Complete setup"},
        {"status": "policy_blocked", "owner": "atlassian_organization_admin", "action": "Allow client"},
        {"status": "ready", "owner": None, "action": None},
    ):
        setup.atlassian_mcp_status.return_value = status
        response = client.get("/auth/connections/atlassian-mcp/status")
        assert response.status_code == 200
        assert response.json() == status
        assert "secret" not in response.text
    setup.prepare_atlassian_mcp.assert_not_called()
    app.dependency_overrides[get_current_user_context] = lambda: caller(account_type="service")
    response = client.get("/auth/connections/atlassian-mcp/status")
    assert response.status_code == 403
    assert setup.atlassian_mcp_status.call_count == 3
    assert client.post("/auth/connections/atlassian-mcp/status").status_code == 405
    assert client.post("/auth/connections/atlassian-mcp/prepare").status_code == 404


@pytest.mark.asyncio
async def test_atlassian_admin_prepare_http_role_boundary(api, monkeypatch):
    from src.shared.identity.oauth_setup import get_oauth_setup

    monkeypatch.setattr(oauth_apps, "atlassian_mcp_config", lambda settings, store: {"registration_mode": "retained-deployment-client"})
    monkeypatch.setattr(oauth_apps, "get_session_factory", lambda: object())
    monkeypatch.setattr(oauth_apps, "process_setup_once", AsyncMock(return_value="resolved"))

    _, app, _ = api
    app.include_router(oauth_apps.router)
    setup = MagicMock()
    setup.prepare_atlassian_mcp.return_value = {"status": "prepared", "return_url": "https://example.test/return"}
    app.dependency_overrides[get_oauth_setup] = lambda: setup
    app.dependency_overrides[get_current_user] = lambda: caller()
    client = TestClient(app, raise_server_exceptions=False)
    denied = client.post("/admin/connections/atlassian-mcp/prepare")
    assert denied.status_code == 403
    setup.prepare_atlassian_mcp.assert_not_called()
    app.dependency_overrides[get_current_user] = lambda: caller().model_copy(update={"is_admin": True})
    permitted = client.post("/admin/connections/atlassian-mcp/prepare")
    assert permitted.status_code == 200, permitted.text
    assert permitted.json()["status"] == "prepared"
    setup.prepare_atlassian_mcp.assert_called_once()


@pytest.mark.asyncio
async def test_jira_consent_creates_only_owner_pointer_after_callback(api, session):
    client, _, identity = api
    started = client.post("/auth/connections/oauth/atlassian/start")
    assert started.status_code == 200, started.text
    assert started.json()["authorization_url"] == "https://jira.example.com/authorize"
    assert started.json()["session_uri"] == "opaque-session"
    params = identity.get_resource_oauth2_token.call_args.kwargs
    assert params["scopes"] == ["read:jira-work", "read:me", "offline_access"]
    assert params["oauth2Flow"] == "USER_FEDERATION"
    assert params["forceAuthentication"] is True
    assert params["resourceOauth2ReturnUrl"] == "https://example.com/api/auth/connections/oauth/return"
    assert params["resourceCredentialProviderName"] == "adp-tools-dev-atlassian-user"
    state = started.json()["state"]
    assert state == params["customState"]
    attempt = (await session.execute(select(OAuthConnectionAttempt))).scalar_one()
    assert attempt.requested_scopes == ["read:jira-work", "read:me", "offline_access"]
    result = client.post("/auth/connections/oauth/return", json={"state": state, "session_uri": "opaque-session"})
    assert result.status_code == 201, result.text
    assert "token" not in result.text
    identity.complete_resource_token_auth.assert_called_once_with(userIdentifier={"userId": "user-alice"}, sessionUri="opaque-session")
    rows = (await session.execute(select(UserCredential))).scalars().all()
    assert len(rows) == 1
    assert rows[0].org_id == "org-acme" and rows[0].user_id == "user-alice"
    assert rows[0].service == "jira" and rows[0].provider == "agentcore-identity"
    assert rows[0].credential_type == "oauth_token" and rows[0].secret_arn.startswith("agentcore-identity:")
    assert rows[0].scopes == {"oauth_scopes": ["read:jira-work", "read:me", "offline_access"]}
    receipts = (await session.execute(select(AuditLog).where(AuditLog.event_type == "oauth_connection_created"))).scalars().all()
    assert len(receipts) == 1
    assert receipts[0].actor_id == "user-alice" and receipts[0].org_id == "org-acme"
    assert receipts[0].details["connection_id"] == rows[0].id
    assert receipts[0].details["provider"] == "atlassian"
    assert "opaque-session" not in str(receipts[0].details)
    from src.auth.vault_schemas import CredentialResponse

    visible = CredentialResponse.from_model(rows[0]).model_dump()
    assert visible["provider"] == "agentcore-identity"
    assert "secret_arn" not in visible
    assert "private-workload-token" not in str(rows[0].__dict__)
    assert client.post("/auth/connections/oauth/return", json={"state": state, "session_uri": "opaque-session"}).status_code == 403


@pytest.mark.asyncio
async def test_callback_rejects_different_owner_and_wrong_session(api, session):
    client, app, identity = api
    client.post("/auth/connections/oauth/github/start")
    state = identity.get_resource_oauth2_token.call_args.kwargs["customState"]
    app.dependency_overrides[get_current_user_context] = lambda: caller("user-bob")
    assert client.post("/auth/connections/oauth/return", json={"state": state, "session_uri": "opaque-session"}).status_code == 403
    app.dependency_overrides[get_current_user_context] = lambda: caller()
    assert client.post("/auth/connections/oauth/return", json={"state": state, "session_uri": "wrong-session"}).status_code == 403
    assert client.post("/auth/connections/oauth/return", json={"state": "unknown", "session_uri": "opaque-session"}).status_code == 403
    identity.complete_resource_token_auth.assert_not_called()
    assert (await session.execute(select(UserCredential))).scalars().all() == []


@pytest.mark.asyncio
async def test_callback_uses_requested_scope_snapshot_not_changed_defaults(api, session, monkeypatch):
    client, _, identity = api
    started = client.post("/auth/connections/oauth/github/start")
    assert started.status_code == 200
    scopes = connections_routes.PROVIDER_SCOPES["github"]
    monkeypatch.setitem(connections_routes.PROVIDER_SCOPES, "github", (scopes[0], ["read:user", "repo"]))
    result = client.post("/auth/connections/oauth/return", json={"state": started.json()["state"], "session_uri": "opaque-session"})
    assert result.status_code == 201
    credential = (await session.execute(select(UserCredential))).scalar_one()
    assert credential.scopes == {"oauth_scopes": ["read:user"]}
    assert identity.get_resource_oauth2_token.call_args.kwargs["scopes"] == ["read:user"]


@pytest.mark.asyncio
async def test_github_observation_is_bound_to_owner_and_removed_at_disconnect(api, session, monkeypatch):
    from src.internal import credential_routes, github_oauth

    monkeypatch.setenv("ADP_TOOLS_GITHUB_MEDIATOR_ENABLED", "true")
    token_exchange = AsyncMock(return_value="synthetic-owner-token")
    observe = AsyncMock(return_value=github_oauth.GithubObservation("213", ("read:user",), {"id": 213}))
    monkeypatch.setattr(credential_routes, "_identity_access_token", token_exchange)
    monkeypatch.setattr(github_oauth, "observe_github_user", observe)
    client, _, _ = api
    started = client.post("/auth/connections/oauth/github/start").json()
    connected = client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]})
    assert connected.status_code == 201, connected.text
    binding = (await session.execute(select(OAuthConnectionBinding))).scalar_one()
    assert binding.user_id == "user-alice" and binding.provider_account_id == "213"
    assert binding.observed_scopes == ["read:user"] and binding.credential_id == connected.json()["id"]
    token_exchange.assert_awaited_once()
    assert token_exchange.call_args.args[0].user_id == token_exchange.call_args.args[1].id == "user-alice"
    observe.assert_awaited_once_with("synthetic-owner-token")
    assert "synthetic-owner-token" not in connected.text
    disconnected = client.delete("/auth/connections/oauth/github")
    assert disconnected.status_code == 200
    assert disconnected.json() == {
        "status": "disconnected",
        "identity_token_revoked": False,
        "provider_access_token_expires_at": None,
        "private_assertion_max_seconds": 30,
        "provider_token_revocation": "not_attempted",
        "revocation_complete": False,
    }
    assert (await session.execute(select(OAuthConnectionBinding))).scalars().all() == []


@pytest.mark.asyncio
async def test_missing_or_invalid_scope_snapshot_requires_new_consent(api, session):
    client, _, identity = api
    started = client.post("/auth/connections/oauth/slack/start").json()
    attempt = (await session.execute(select(OAuthConnectionAttempt))).scalar_one()
    for snapshot in (None, ["users:read", "users:read"], ["bad scope"], []):
        attempt.requested_scopes = snapshot
        await session.commit()
        response = client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]})
        assert response.status_code == 403
        assert response.json()["detail"]["error"] == "invalid_consent"
    identity.complete_resource_token_auth.assert_not_called()
    assert (await session.execute(select(UserCredential))).scalars().all() == []


@pytest.mark.asyncio
async def test_slack_read_consent_records_provider_identity_and_disconnect_clears_binding(api, session, monkeypatch):
    from src.internal import credential_routes, slack_reader

    monkeypatch.setenv("ADP_TOOLS_SLACK_MEDIATOR_ENABLED", "true")
    token_exchange = AsyncMock(return_value="synthetic-owner-token")
    observe = AsyncMock(return_value=slack_reader.SlackIdentityObservation("U00000001", "T00000001", ("users:read",)))
    monkeypatch.setattr(credential_routes, "_identity_access_token", token_exchange)
    monkeypatch.setattr(slack_reader, "observe_slack_identity", observe)
    client, _, identity = api
    started = client.post("/auth/connections/oauth/slack/start").json()
    assert identity.get_resource_oauth2_token.call_args.kwargs["scopes"] == ["users:read"]
    connected = client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]})
    assert connected.status_code == 201, connected.text
    binding = (await session.execute(select(OAuthConnectionBinding))).scalar_one()
    assert binding.user_id == "user-alice" and binding.provider_account_id == "T00000001:U00000001"
    assert binding.observed_scopes == ["users:read"] and binding.credential_id == connected.json()["id"]
    token_exchange.assert_awaited_once()
    observe.assert_awaited_once_with("synthetic-owner-token")
    assert "synthetic-owner-token" not in connected.text
    assert client.delete("/auth/connections/oauth/slack").status_code == 200
    assert (await session.execute(select(OAuthConnectionBinding))).scalars().all() == []


@pytest.mark.asyncio
async def test_slack_write_first_connection_requires_explicit_request_and_vendor_grant(api, session, monkeypatch):
    from src.internal import credential_routes, slack_reader

    monkeypatch.setenv("ADP_TOOLS_SLACK_MEDIATOR_ENABLED", "true")
    monkeypatch.setattr(credential_routes, "_identity_access_token", AsyncMock(return_value="synthetic-owner-token"))
    observe = AsyncMock(return_value=slack_reader.SlackIdentityObservation("U00000001", "T00000001", ("chat:write", "users:read")))
    monkeypatch.setattr(slack_reader, "observe_slack_identity", observe)
    client, _, identity = api
    monkeypatch.setitem(connections_routes.PROVIDER_SCOPES, "slack", ("slack", ["users:read", "chat:write"]))
    read_start = client.post("/auth/connections/oauth/slack/start")
    assert read_start.status_code == 200
    assert identity.get_resource_oauth2_token.call_args.kwargs["scopes"] == ["users:read"]
    write_start = client.post("/auth/connections/oauth/slack/start", json={"chat_write": True})
    assert write_start.status_code == 200
    assert identity.get_resource_oauth2_token.call_args.kwargs["scopes"] == ["users:read", "chat:write"]
    callback = {"state": write_start.json()["state"], "session_uri": write_start.json()["session_uri"]}
    connected = client.post("/auth/connections/oauth/return", json=callback)
    assert connected.status_code == 201, connected.text
    pointer = (await session.execute(select(UserCredential))).scalar_one()
    binding = (await session.execute(select(OAuthConnectionBinding))).scalar_one()
    assert pointer.scopes == {"oauth_scopes": ["users:read", "chat:write"]}
    assert binding.observed_scopes == ["chat:write", "users:read"]
    assert binding.credential_id == connected.json()["id"]
    observe.assert_awaited_once_with("synthetic-owner-token")
    assert "synthetic-owner-token" not in connected.text


@pytest.mark.asyncio
async def test_slack_write_reconsent_requires_explicit_request_and_renews_owned_binding(api, session, monkeypatch):
    from src.internal import credential_routes, slack_oauth, slack_reader
    from src.internal.tools_connection import connection_scopes

    monkeypatch.setenv("ADP_TOOLS_SLACK_MEDIATOR_ENABLED", "true")
    monkeypatch.setattr(slack_oauth, "get_settings", connections_routes.get_settings)
    monkeypatch.setattr(credential_routes, "_identity_access_token", AsyncMock(return_value="synthetic-owner-token"))
    observation = AsyncMock(return_value=slack_reader.SlackIdentityObservation("U00000001", "T00000001", ("users:read",)))
    monkeypatch.setattr(slack_reader, "observe_slack_identity", observation)
    client, _, identity = api
    started = client.post("/auth/connections/oauth/slack/start").json()
    original = client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]})
    assert original.status_code == 201, original.text
    old_id = original.json()["id"]
    binding = (await session.execute(select(OAuthConnectionBinding))).scalar_one()
    old_revision = binding.revision
    old_grant = binding.observed_scopes[:]
    assert client.post("/auth/connections/oauth/slack/start").status_code == 409
    assert client.post("/auth/connections/oauth/github/start", json={"chat_write": True}).status_code == 400
    assert client.post("/auth/connections/oauth/slack/start", json={"chat_write": "true"}).status_code == 422
    write_start = client.post("/auth/connections/oauth/slack/start", json={"chat_write": True})
    assert write_start.status_code == 200, write_start.text
    assert identity.get_resource_oauth2_token.call_args.kwargs["scopes"] == ["users:read", "chat:write"]
    assert identity.get_resource_oauth2_token.call_args.kwargs["forceAuthentication"] is True
    state_digest = hashlib.sha256(write_start.json()["state"].encode()).hexdigest()
    pending = (await session.execute(select(OAuthConnectionAttempt).where(OAuthConnectionAttempt.state_digest == state_digest))).scalar_one()
    assert pending.requested_scopes == ["users:read", "chat:write"]
    pointer = (await session.execute(select(UserCredential))).scalar_one()
    assert pointer.scopes == {"oauth_scopes": ["users:read"]} and binding.revision == old_revision
    connection = {"tenant_id": "org-acme", "owner_id": "user-alice", "workload_name": "adp-tools-dev-oauth-user"}
    read, reason = await connection_scopes(session, tool="slack___get_user", **connection)
    denied, missing = await connection_scopes(session, tool="slack___post_message", **connection)
    assert read == ["users:read"] and reason is None and denied == [] and missing == "missing_scope"
    observation.return_value = slack_reader.SlackIdentityObservation("U00000001", "T00000001", ("chat:write", "users:read"))
    callback = {"state": write_start.json()["state"], "session_uri": write_start.json()["session_uri"]}
    completed = client.post("/auth/connections/oauth/return", json=callback)
    assert completed.status_code == 201, completed.text
    assert completed.json()["id"] == old_id
    assert pointer.scopes == {"oauth_scopes": ["users:read", "chat:write"]}
    assert binding.revision != old_revision and binding.observed_scopes == ["chat:write", "users:read"]
    assert binding.provider_account_id == "T00000001:U00000001" and old_grant == ["users:read"]
    assert binding.credential_digest == slack_oauth.credential_digest(pointer)
    audited = (await session.execute(select(AuditLog).where(AuditLog.event_type == "oauth_connection_reconsented"))).scalar_one()
    assert audited.details["connection_id"] == old_id
    assert client.post("/auth/connections/oauth/return", json=callback).status_code == 403
    assert "synthetic-owner-token" not in completed.text


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ("scope_missing", "changed_account"))
async def test_slack_write_consent_refuses_provider_downgrade_or_account_switch(api, session, monkeypatch, fault):
    from src.internal import credential_routes, slack_oauth, slack_reader

    monkeypatch.setenv("ADP_TOOLS_SLACK_MEDIATOR_ENABLED", "true")
    monkeypatch.setattr(slack_oauth, "get_settings", connections_routes.get_settings)
    monkeypatch.setattr(credential_routes, "_identity_access_token", AsyncMock(return_value="synthetic-owner-token"))
    observation = AsyncMock(return_value=slack_reader.SlackIdentityObservation("U00000001", "T00000001", ("users:read",)))
    monkeypatch.setattr(slack_reader, "observe_slack_identity", observation)
    client, _, identity = api
    read_start = client.post("/auth/connections/oauth/slack/start").json()
    callback = {"state": read_start["state"], "session_uri": read_start["session_uri"]}
    assert client.post("/auth/connections/oauth/return", json=callback).status_code == 201
    credential = (await session.execute(select(UserCredential))).scalar_one()
    binding = (await session.execute(select(OAuthConnectionBinding))).scalar_one()
    prior_revision = binding.revision
    write_start = client.post("/auth/connections/oauth/slack/start", json={"chat_write": True}).json()
    observation.return_value = slack_reader.SlackIdentityObservation(
        "U00000002" if fault == "changed_account" else "U00000001",
        "T00000001",
        ("chat:write", "users:read") if fault == "changed_account" else ("users:read",),
    )
    refused = client.post("/auth/connections/oauth/return", json={"state": write_start["state"], "session_uri": write_start["session_uri"]})
    assert refused.status_code == 403
    assert refused.json()["detail"]["error"] == ("write_scope_not_granted" if fault == "scope_missing" else "slack_account_changed")
    assert credential.scopes == {"oauth_scopes": ["users:read"]} and binding.revision == prior_revision
    assert binding.observed_scopes == ["users:read"] and identity.complete_resource_token_auth.call_count == 2


@pytest.mark.asyncio
async def test_slack_write_consent_is_unavailable_without_mediator(api, session, monkeypatch):
    client, _, identity = api
    assert client.post("/auth/connections/oauth/slack/start", json={"chat_write": True}).status_code == 503
    identity.get_resource_oauth2_token.assert_not_called()
    monkeypatch.setenv("ADP_TOOLS_SLACK_MEDIATOR_ENABLED", "true")
    started = client.post("/auth/connections/oauth/slack/start", json={"chat_write": True}).json()
    monkeypatch.delenv("ADP_TOOLS_SLACK_MEDIATOR_ENABLED")
    assert client.post("/auth/connections/oauth/return", json={"state": started["state"], "session_uri": started["session_uri"]}).status_code == 503
    identity.complete_resource_token_auth.assert_not_called()
    assert (await session.execute(select(UserCredential))).scalars().all() == []


@pytest.mark.asyncio
async def test_expired_attempt_and_identity_failure_do_not_create_pointer(api, session):
    client, _, identity = api
    client.post("/auth/connections/oauth/slack/start")
    state = identity.get_resource_oauth2_token.call_args.kwargs["customState"]
    attempt = (await session.execute(select(OAuthConnectionAttempt))).scalar_one()
    attempt.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.commit()
    assert client.post("/auth/connections/oauth/return", json={"state": state, "session_uri": "opaque-session"}).status_code == 403
    attempt.expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.commit()
    identity.complete_resource_token_auth.side_effect = RuntimeError("secret must never be returned")
    result = client.post("/auth/connections/oauth/return", json={"state": state, "session_uri": "opaque-session"})
    assert result.status_code == 502 and "secret must never" not in result.text
    assert (await session.execute(select(UserCredential))).scalars().all() == []


def test_unauthorized_or_unconfigured_start(api, monkeypatch):
    client, app, identity = api
    app.dependency_overrides[get_current_user_context] = lambda: caller(account_type="service")
    assert client.post("/auth/connections/oauth/atlassian/start").status_code == 403
    app.dependency_overrides[get_current_user_context] = lambda: caller()
    assert client.post("/auth/connections/oauth/unknown/start").status_code == 404
    monkeypatch.setattr(connections_routes, "get_settings", lambda: SimpleNamespace(oauth_workload_name="", oauth_return_url=""))
    assert client.post("/auth/connections/oauth/atlassian/start").status_code == 503
    identity.get_resource_oauth2_token.assert_not_called()


@pytest.mark.asyncio
async def test_disconnect_removes_only_owned_pointer_and_cancels_pending_consent(api, session):
    client, app, identity = api
    pointer = UserCredential(
        id="oauth-alice",
        org_id="org-acme",
        user_id="user-alice",
        service="jira",
        label="AgentCore OAuth",
        credential_type="oauth_token",
        provider="agentcore-identity",
        secret_arn="agentcore-identity:adp-tools-dev-oauth-user:atlassian",
        scopes={"oauth_scopes": ["read:jira-work", "read:me", "offline_access"]},
        agent_consent=True,
    )
    session.add(pointer)
    await session.commit()
    app.dependency_overrides[get_current_user_context] = lambda: caller("user-bob")
    other = client.delete("/auth/connections/oauth/atlassian")
    assert other.status_code == 200
    assert (await session.execute(select(UserCredential).where(UserCredential.id == "oauth-alice"))).scalar_one_or_none()
    app.dependency_overrides[get_current_user_context] = lambda: caller()
    result = client.delete("/auth/connections/oauth/atlassian")
    assert result.status_code == 200
    assert result.json() == {
        "status": "disconnected",
        "identity_token_revoked": False,
        "provider_access_token_expires_at": None,
        "private_assertion_max_seconds": 30,
        "provider_token_revocation": "not_attempted",
        "revocation_complete": False,
    }
    assert (await session.execute(select(UserCredential))).scalars().all() == []
    receipts = (await session.execute(select(AuditLog).where(AuditLog.event_type == "oauth_connection_disconnected"))).scalars().all()
    assert len(receipts) == 1
    assert receipts[0].details["connection_id"] == "oauth-alice"
    assert receipts[0].details["private_assertion_max_seconds"] == 30
    assert receipts[0].details["provider_token_revocation"] == "not_attempted"
    assert receipts[0].details["revocation_complete"] is False
    assert receipts[0].details["provider_access_token_expires_at"] is None
    assert receipts[0].actor_id == "user-alice" and receipts[0].details["user_id"] == "user-alice"
    assert client.delete("/auth/connections/oauth/atlassian").status_code == 200
    started = client.post("/auth/connections/oauth/atlassian/start")
    state = started.json()["state"]
    assert client.delete("/auth/connections/oauth/atlassian").status_code == 200
    refused = client.post("/auth/connections/oauth/return", json={"state": state, "session_uri": "opaque-session"})
    assert refused.status_code == 403
    identity.complete_resource_token_auth.assert_not_called()
    cancelled = (await session.execute(select(AuditLog).where(AuditLog.event_type == "oauth_connection_cancelled"))).scalars().all()
    assert len(cancelled) == 1 and cancelled[0].actor_id == "user-alice"
    reconnect = client.post("/auth/connections/oauth/atlassian/start")
    result = client.post("/auth/connections/oauth/return", json={"state": reconnect.json()["state"], "session_uri": "opaque-session"})
    assert result.status_code == 201
    created = (await session.execute(select(AuditLog).where(AuditLog.event_type == "oauth_connection_created"))).scalars().all()
    assert len(created) == 1 and created[0].details["connection_id"] == result.json()["id"]
    assert created[0].details["connection_id"] != receipts[0].details["connection_id"]
    assert created[0].actor_id == receipts[0].actor_id == "user-alice"


@pytest.mark.asyncio
async def test_generic_vault_delete_does_not_treat_identity_pointer_as_secret(api, session):
    from src.auth import vault_routes

    client, app, _ = api
    app.include_router(vault_routes.router)
    sm = MagicMock()
    app.dependency_overrides[vault_routes.get_secrets_manager] = lambda: sm
    session.add(
        UserCredential(
            id="oauth-alice",
            org_id="org-acme",
            user_id="user-alice",
            service="jira",
            label="AgentCore OAuth",
            credential_type="oauth_token",
            provider="agentcore-identity",
            secret_arn="agentcore-identity:adp-tools-dev-oauth-user:atlassian",
        )
    )
    await session.commit()
    result = client.delete("/auth/credentials/oauth-alice")
    assert result.status_code == 409 and result.json()["detail"]["error"] == "use_oauth_disconnect"
    sm.delete_secret.assert_not_called()
    assert (await session.execute(select(UserCredential).where(UserCredential.id == "oauth-alice"))).scalar_one_or_none()


@pytest.mark.parametrize("state", [None, "unknown", "active"])
def test_browser_return_redirects_to_settings_without_completing_consent(api, state):
    client, _, identity = api
    if state == "active":
        state = client.post("/auth/connections/oauth/github/start").json()["state"]
    response = client.get("/auth/connections/oauth/return", params={"state": state} if state else {}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/settings/connections?oauth_consent=returned"
    assert "opaque-session" not in response.headers["location"]
    failed = client.get("/auth/connections/oauth/return?error=access_denied", follow_redirects=False)
    assert failed.headers["location"] == "/settings/connections?oauth_consent=error"
    identity.complete_resource_token_auth.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ("foreign_owner", "wrong_state", "wrong_session", "replayed_callback"))
async def test_refused_callback_never_exchanges_or_observes_another_token(api, session, monkeypatch, fault):
    from src.internal import credential_routes, github_oauth

    monkeypatch.setenv("ADP_TOOLS_GITHUB_MEDIATOR_ENABLED", "true")
    token_exchange = AsyncMock(return_value="synthetic-owner-token")
    provider = AsyncMock(return_value=github_oauth.GithubObservation("213", ("read:user",), {"id": 213}))
    monkeypatch.setattr(credential_routes, "_identity_access_token", token_exchange)
    monkeypatch.setattr(github_oauth, "observe_github_user", provider)
    client, app, identity = api
    started = client.post("/auth/connections/oauth/github/start")
    assert started.status_code == 200
    attempt = started.json()
    callback = {"state": attempt["state"], "session_uri": attempt["session_uri"]}
    if fault == "foreign_owner":
        app.dependency_overrides[get_current_user_context] = lambda: caller("user-bob")
    elif fault == "wrong_state":
        callback["state"] = "foreign-state"
    elif fault == "wrong_session":
        callback["session_uri"] = "foreign-session"
    elif fault == "replayed_callback":
        assert client.post("/auth/connections/oauth/return", json=callback).status_code == 201
    before = (identity.complete_resource_token_auth.call_count, token_exchange.await_count, provider.await_count)
    refused = client.post("/auth/connections/oauth/return", json=callback)
    assert refused.status_code == 403
    assert (identity.complete_resource_token_auth.call_count, token_exchange.await_count, provider.await_count) == before
    assert provider.await_count == (1 if fault == "replayed_callback" else 0)
    assert "synthetic-owner-token" not in refused.text


@pytest.mark.asyncio
async def test_provider_readiness_is_authenticated_and_distinguishes_failed_checks(api):
    client, app, _ = api
    from src.shared.identity.oauth_setup import get_oauth_setup

    setup = MagicMock()
    setup.status.side_effect = [
        {"provider": "github", "service": "github", "status": "registered"},
        {"provider": "atlassian", "service": "jira", "status": "setup_required"},
        RuntimeError("private provider error"),
    ]
    app.dependency_overrides[get_oauth_setup] = lambda: setup
    result = client.get("/auth/connections/oauth/providers")
    assert result.status_code == 200
    assert [item["status"] for item in result.json()["providers"]] == ["registered", "setup_required", "unavailable"]
    assert "private" not in result.text
    setup.register.assert_not_called()
    app.dependency_overrides[get_current_user_context] = lambda: caller(account_type="service")
    setup.reset_mock()
    assert client.get("/auth/connections/oauth/providers").status_code == 403
    setup.status.assert_not_called()


@pytest.mark.asyncio
async def test_atlassian_dynamic_admin_commits_intent_before_worker(api, session, monkeypatch):
    from src.shared.identity.oauth_setup import get_oauth_setup
    from src.shared.models.oauth_setup import OAuthRecoveryJob, OAuthSetupState

    _, app, _ = api
    app.include_router(oauth_apps.router)
    setup = MagicMock()
    plan = {"registration_mode": "dynamic-client-registration", "resource": "synthetic-pinned-resource"}
    setup.prepare_atlassian_mcp.return_value = {"status": "setup_required"}
    monkeypatch.setattr(oauth_apps, "atlassian_mcp_config", lambda settings, store: plan)
    factory = object()
    monkeypatch.setattr(oauth_apps, "get_session_factory", lambda: factory)
    called = []

    async def consume(sessions, *, setup, owner, now):
        assert sessions is factory and owner.startswith("admin-")
        assert not session.in_transaction()
        called.append(now)
        return "idle"

    monkeypatch.setattr(oauth_apps, "process_setup_once", consume)
    app.dependency_overrides[get_oauth_setup] = lambda: setup
    app.dependency_overrides[get_current_user] = lambda: caller().model_copy(update={"is_admin": True})
    response = TestClient(app, raise_server_exceptions=False).post("/admin/connections/atlassian-mcp/prepare")
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "setup_required"}
    assert len(called) == 1
    state = await session.get(OAuthSetupState, "atlassian-mcp")
    job = await session.get(OAuthRecoveryJob, (await session.execute(select(OAuthRecoveryJob.id))).scalar_one())
    assert state.phase == "pending" and state.registration_mode == "dynamic-client-registration"
    assert job.state == "pending" and job.expected_revision == state.config_digest
    setup.prepare_atlassian_mcp.assert_called_once_with(before_effects=None)


@pytest.mark.asyncio
async def test_atlassian_status_reads_only_matching_tenant_policy(api, session):
    from src.shared.identity.oauth_setup import get_oauth_setup
    from src.shared.identity.oauth_setup_store import record_tenant_policy_observation
    from src.shared.models.oauth_setup import OAuthSetupState

    _, app, _ = api
    setup = MagicMock()
    setup.atlassian_mcp_status.side_effect = lambda *, policy_result: {
        "status": "policy_blocked" if policy_result == "blocked" else "ready" if policy_result == "allowed" else "setup_required"
    }
    app.dependency_overrides[get_oauth_setup] = lambda: setup
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/auth/connections/atlassian-mcp/status").json() == {"status": "setup_required"}
    now = datetime.now(UTC)
    session.add(
        OAuthSetupState(
            deployment_key="atlassian-mcp",
            tenant_id="platform",
            registration_mode="retained-deployment-client",
            config_digest="a" * 64,
            phase="prepared",
            updated_at=now,
        )
    )
    await session.flush()
    await record_tenant_policy_observation(
        session,
        setup_key="atlassian-mcp",
        tenant_id="org-unrelated",
        config_digest="a" * 64,
        result="allowed",
        evidence_digest="b" * 64,
        now=now,
    )
    await session.commit()
    assert client.get("/auth/connections/atlassian-mcp/status").json() == {"status": "setup_required"}
    await record_tenant_policy_observation(
        session,
        setup_key="atlassian-mcp",
        tenant_id="org-acme",
        config_digest="a" * 64,
        result="blocked",
        evidence_digest="c" * 64,
        now=now,
    )
    await session.commit()
    assert client.get("/auth/connections/atlassian-mcp/status").json() == {"status": "policy_blocked"}
    assert setup.atlassian_mcp_status.call_args.kwargs == {"policy_result": "blocked"}
    state = await session.get(OAuthSetupState, "atlassian-mcp")
    state.config_digest = "d" * 64
    await session.commit()
    assert client.get("/auth/connections/atlassian-mcp/status").json() == {"status": "setup_required"}
