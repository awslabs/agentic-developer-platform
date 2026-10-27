"""Mounted workspace aliases retain login discovery after selected-org removal."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi import Depends
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from src.admin import membership_revocation
from src.admin.org_members import add_user_to_org
from src.app import create_app
from src.auth import dependencies, tenant_context
from src.auth.workspaces import get_workspace_claims
from src.shared.database import get_db
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, User
from src.shared.schemas.auth import TokenContext


@pytest.fixture
async def bootstrap(db_session, monkeypatch):
    context = TokenContext(
        user_id="native-login",
        org_id="removed-org",
        team_id="",
        department_id="",
        account_type="human",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    validator = MagicMock(validate_token=MagicMock(return_value=object()))
    monkeypatch.setattr(dependencies, "_get_cognito_validator", lambda: validator)
    monkeypatch.setattr(dependencies, "_cognito_claims_to_context", lambda _: context)
    monkeypatch.setattr(
        tenant_context,
        "get_settings",
        lambda: SimpleNamespace(token_secret_key="offline-workspace-alias-test-secret", cognito_user_pool_id="test-pool"),
    )
    apply_context = tenant_context.apply_context
    monkeypatch.setattr(tenant_context, "apply_context", lambda current, lease: apply_context(current, lease, db_session))
    require_not_revoked = membership_revocation.require_not_revoked_context
    monkeypatch.setattr(membership_revocation, "require_not_revoked_context", lambda current: require_not_revoked(current, db_session))
    monkeypatch.setattr(membership_revocation, "project_member_org_ids", AsyncMock())
    db_session.add_all([Organization(id="removed-org", name="Removed"), Organization(id="surviving-org", name="Surviving")])
    await db_session.flush()
    db_session.add(User(id="native-user", org_id="removed-org", team_id="", email="native@example.test", cognito_sub=context.user_id))
    await db_session.flush()
    db_session.add(TenantMembership(id="removed-membership", user_id="native-user", tenant_id="removed-org", role="member", is_active=True))
    await db_session.commit()
    lease = await tenant_context.issue_context(db_session, context, "removed-org")
    claims = MagicMock(set=AsyncMock(side_effect=lambda subject, values: ({}, values)))
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_workspace_claims] = lambda: claims

    # Even a function with the same name must not acquire the bootstrap exception.
    async def list_workspaces(current=Depends(dependencies.get_current_user)):
        return {"org_id": current.org_id}

    for path in ("/tenant-private", "/auth/private", "/auth/workspaces/private", "/workspaces-lookalike"):
        app.add_api_route(path, list_workspaces, methods=["GET"])
    return SimpleNamespace(app=app, context=context, validator=validator, claims=claims, lease=lease)


async def revoke(db):
    await membership_revocation.revoke_membership(db, org_id="removed-org", user_id="native-user")


@pytest.mark.parametrize("prefix", ["", "/auth"])
@pytest.mark.parametrize("root_path", ["", "/api"])
@pytest.mark.parametrize("trailing_slash", [False, True])
@pytest.mark.parametrize("surviving_membership", [False, True])
async def test_actual_mounted_discovery_excludes_revoked_org(db_session, bootstrap, prefix, root_path, trailing_slash, surviving_membership):
    if surviving_membership:
        await add_user_to_org(db_session, user_id="native-user", org_id="surviving-org")
        await db_session.commit()
    await revoke(db_session)
    transport = ASGITransport(app=bootstrap.app, root_path=root_path)
    async with AsyncClient(transport=transport, base_url="http://test", follow_redirects=True) as client:
        response = await client.get(
            root_path + prefix + "/workspaces" + ("/" if trailing_slash else ""), headers={"Authorization": "Bearer original-login"}
        )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["org_id"] for item in items] == (["surviving-org"] if surviving_membership else [])
    assert all(item["role"] == "member" and not item["is_current"] for item in items)
    if trailing_slash:
        assert [redirect.status_code for redirect in response.history] == [307]
    bootstrap.validator.validate_token.assert_called_once_with("original-login")
    bootstrap.claims.set.assert_not_awaited()


@pytest.mark.parametrize("prefix", ["", "/auth"])
@pytest.mark.parametrize("operation", ["select", "context"])
async def test_actual_mounted_exchange_checks_target_membership(db_session, bootstrap, prefix, operation):
    target = await add_user_to_org(db_session, user_id="native-user", org_id="surviving-org")
    await db_session.commit()
    await revoke(db_session)
    transport = ASGITransport(app=bootstrap.app, root_path="/api")
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        path = "/api" + prefix + "/workspaces/" + operation
        denied = await client.post(path, json={"org_id": "removed-org"}, headers={"Authorization": "Bearer original-login"})
        assert denied.status_code == 403
        bootstrap.claims.set.assert_not_awaited()
        allowed = await client.post(path, json={"org_id": "surviving-org"}, headers={"Authorization": "Bearer original-login"})
    assert allowed.status_code == 200, allowed.text
    result = allowed.json()
    if operation == "select":
        assert result["org_id"] == "surviving-org" and result["user_id"] == target.id and result["role"] == "member"
        bootstrap.claims.set.assert_awaited_once_with(
            "native-login", {"custom:org_id": "surviving-org", "custom:team_id": "", "custom:department_id": "", "custom:role": "member"}
        )
    else:
        applied = await tenant_context.apply_context(bootstrap.context, result["context_token"])
        assert result["tenant_id"] == applied.org_id == "surviving-org" and result["canonical_user_id"] == target.id
        bootstrap.claims.set.assert_not_awaited()
    removed = await db_session.scalar(select(TenantMembership).where(TenantMembership.id == "removed-membership"))
    assert removed.revoked_at is not None and not removed.is_active


@pytest.mark.parametrize("prefix", ["", "/auth"])
@pytest.mark.parametrize("operation", ["", "/select", "/context"])
async def test_revoked_lease_cannot_use_bootstrap_exception(db_session, bootstrap, prefix, operation):
    await revoke(db_session)
    envelope = "adpctx1~" + bootstrap.lease["context_token"] + "~original-login"
    async with AsyncClient(transport=ASGITransport(app=bootstrap.app), base_url="http://test") as client:
        response = await client.request(
            "POST" if operation else "GET",
            prefix + "/workspaces" + operation,
            json={"org_id": "surviving-org"} if operation else None,
            headers={"Authorization": "Bearer " + envelope},
        )
    assert response.status_code == 403 and response.json()["detail"]["error"] == "tenant_not_visible"
    bootstrap.validator.validate_token.assert_called_once_with("original-login")
    bootstrap.claims.set.assert_not_awaited()


@pytest.mark.parametrize("prefix", ["", "/auth"])
@pytest.mark.parametrize("operation", ["", "/select", "/context"])
async def test_workspace_bootstrap_still_validates_jwt(db_session, bootstrap, prefix, operation):
    await revoke(db_session)
    bootstrap.validator.validate_token.side_effect = jwt.InvalidTokenError("invalid test signature")
    async with AsyncClient(transport=ASGITransport(app=bootstrap.app), base_url="http://test") as client:
        response = await client.request(
            "POST" if operation else "GET",
            prefix + "/workspaces" + operation,
            json={"org_id": "surviving-org"} if operation else None,
            headers={"Authorization": "Bearer invalid-login"},
        )
    assert response.status_code == 401 and response.json()["detail"]["error"] == "invalid_token"
    bootstrap.claims.set.assert_not_awaited()


@pytest.mark.parametrize(
    "path",
    [
        "/tenant-private",
        "/auth/private",
        "/auth/workspaces/private",
        "/workspaces-lookalike",
        "/workflow-permissions",
        "/auth/workflow-permissions",
        "/v1/products",
        "/v1/products/retained-product/projects/retained-project",
    ],
)
async def test_other_tenant_handlers_remain_fail_closed(db_session, bootstrap, path):
    await revoke(db_session)
    async with AsyncClient(transport=ASGITransport(app=bootstrap.app), base_url="http://test") as client:
        response = await client.get(path, headers={"Authorization": "Bearer original-login"})
    assert response.status_code == 403 and response.json()["detail"]["error"] == "tenant_membership_revoked"


@pytest.mark.parametrize("prefix", ["", "/auth"])
@pytest.mark.parametrize("operation", ["", "/select", "/context"])
async def test_service_tokens_cannot_use_human_workspace_handlers(db_session, bootstrap, monkeypatch, prefix, operation):
    await revoke(db_session)
    monkeypatch.setattr(dependencies, "_cognito_claims_to_context", lambda _: bootstrap.context.model_copy(update={"account_type": "service"}))
    async with AsyncClient(transport=ASGITransport(app=bootstrap.app), base_url="http://test") as client:
        response = await client.request(
            "POST" if operation else "GET",
            prefix + "/workspaces" + operation,
            json={"org_id": "surviving-org"} if operation else None,
            headers={"Authorization": "Bearer service-login"},
        )
    assert response.status_code == 403
    bootstrap.claims.set.assert_not_awaited()
