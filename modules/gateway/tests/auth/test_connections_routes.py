"""Identity consent is bound to a signed-in ADP owner, not a caller-supplied ID."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.auth import connections_routes
from src.auth.middleware import get_current_user_context
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.base import Base
from src.shared.models.organization import Department, Organization, Team, User
from src.shared.models.vault import OAuthConnectionAttempt, UserCredential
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
    identity = MagicMock()
    identity.get_workload_access_token_for_user_id.return_value = {"workloadAccessToken": "private-workload-token"}
    identity.get_resource_oauth2_token.return_value = {"authorizationUrl": "https://jira.example.com/authorize", "sessionUri": "opaque-session"}
    app = FastAPI()
    app.include_router(connections_routes.router)

    async def db_override():
        yield session

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_user_context] = lambda: caller()
    app.dependency_overrides[connections_routes.get_identity_client] = lambda: identity
    return TestClient(app, raise_server_exceptions=False), app, identity


@pytest.mark.asyncio
async def test_jira_consent_creates_only_owner_pointer_after_callback(api, session):
    client, _, identity = api
    started = client.post("/auth/connections/oauth/atlassian/start")
    assert started.status_code == 200, started.text
    assert started.json()["authorization_url"] == "https://jira.example.com/authorize"
    assert started.json()["session_uri"] == "opaque-session"
    params = identity.get_resource_oauth2_token.call_args.kwargs
    assert params["scopes"] == ["read:jira-work"]
    assert params["oauth2Flow"] == "USER_FEDERATION"
    assert params["resourceOauth2ReturnUrl"] == "https://example.com/api/auth/connections/oauth/return"
    assert params["resourceCredentialProviderName"] == "adp-tools-dev-atlassian-user"
    state = started.json()["state"]
    assert state == params["customState"]
    result = client.post("/auth/connections/oauth/return", json={"state": state, "session_uri": "opaque-session"})
    assert result.status_code == 201, result.text
    assert "token" not in result.text
    identity.complete_resource_token_auth.assert_called_once_with(userIdentifier={"userId": "user-alice"}, sessionUri="opaque-session")
    rows = (await session.execute(select(UserCredential))).scalars().all()
    assert len(rows) == 1
    assert rows[0].org_id == "org-acme" and rows[0].user_id == "user-alice"
    assert rows[0].service == "jira" and rows[0].provider == "agentcore-identity"
    assert rows[0].credential_type == "oauth_token" and rows[0].secret_arn.startswith("agentcore-identity:")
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
        scopes={"oauth_scopes": ["read:jira-work"]},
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
    assert result.status_code == 200 and result.json() == {"status": "disconnected", "identity_token_revoked": False}
    assert (await session.execute(select(UserCredential))).scalars().all() == []
    receipts = (await session.execute(select(AuditLog).where(AuditLog.event_type == "oauth_connection_disconnected"))).scalars().all()
    assert len(receipts) == 1
    assert receipts[0].details["connection_id"] == "oauth-alice"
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
