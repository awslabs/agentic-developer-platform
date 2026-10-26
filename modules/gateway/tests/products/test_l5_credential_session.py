"""L5 selected-role sessions require independently current work and a verified role."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import update

from src.auth.aws_connection_authority import connection_binding
from src.internal import assume_role_routes
from src.internal.assume_role_routes import get_secrets_manager
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.l5_credential_routes import (
    L5WorkPermit,
    get_l5_work_authorizer,
    verify_assumed_session,
)
from src.internal.sts_assume_service import AssumeRoleResult
from src.shared.models.vault import CredentialServiceDelegation, UserCredential
from tests.products.test_i01 import HEADERS, REQUEST


async def setup_broker(test_client, db_session, app, source_member, monkeypatch):
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    monkeypatch.setenv("ADP_GATEWAY_ACCOUNT_ID", "999999999999")
    credential = UserCredential(
        org_id=source_member.org_id,
        user_id=source_member.user_id,
        agent_consent=True,
        service="aws",
        credential_type="aws_role",
        label="synthetic-selected-role",
        secret_arn="test-secret",
        aws_external_id="test-external-id",
        aws_verified_at=datetime.now(UTC),
        aws_verification_attempt="verification-a",
        aws_verified_version_id="version-1",
        scopes={
            "account_id": "123456789012",
            "role_arn": "arn:aws:iam::123456789012:role/MyTeamAgentRole",
            "source": "imported_role",
            "status": "verified",
        },
    )
    db_session.add(credential)
    await db_session.flush()
    credential.aws_verified_binding = connection_binding(credential)
    grant = CredentialServiceDelegation(
        tenant_id=source_member.org_id,
        credential_id=credential.id,
        service_id="l5-worker",
        product_id=product_id,
        project_id=project_id,
        created_by=source_member.user_id,
        operations=["product:read", "credential:session"],
        sources=[
            {
                "tenant_id": source_member.org_id,
                "project_id": project_id,
                "source_connection_id": credential.id,
                "record_type": "credential",
                "record_id": credential.id,
                "record_revision": "version-1",
            }
        ],
        capabilities=[],
        visibility="restricted",
        revision=3,
        operation_id="operation-a",
        attempt_id="attempt-a",
        lease_fence=2,
        binding_generation=4,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    db_session.add(grant)
    await db_session.commit()
    service = source_member.model_copy(
        update={
            "user_id": "iam-agent:l5-worker",
            "agent_registry_id": "l5-worker",
            "org_id": "platform-service",
            "account_type": "service",
            "auth_source": "iam",
            "scope": "internal",
            "credential_scopes": ["l5:credential-session"],
        }
    )

    async def verified(request: Request):
        request.state.token_context = service

    app.dependency_overrides[verify_internal_or_irsa] = verified
    request_body = {
        "delegation_id": grant.id,
        "delegation_revision": 3,
        "operation_id": "operation-a",
        "attempt_id": "attempt-a",
        "connection_ref": {
            "tenant_id": source_member.org_id,
            "project_id": project_id,
            "source_connection_id": credential.id,
            "record_type": "credential",
            "record_id": credential.id,
            "record_revision": "version-1",
        },
    }
    permit = L5WorkPermit(
        tenant_id=source_member.org_id,
        product_id=product_id,
        project_id=project_id,
        source_connection_id=credential.id,
        operation_id="operation-a",
        attempt_id="attempt-a",
        lease_fence=2,
        binding_generation=4,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    async def authorize(grant, body):
        return permit

    manager = MagicMock()
    manager.current_version_id.return_value = "version-1"
    manager.get_secret_at_version.return_value = (
        json.dumps(
            {
                "role_arn": credential.scopes["role_arn"],
                "external_id": "test-external-id",
                "account_id": "123456789012",
                "session_duration_seconds": 900,
                "default_region": "us-west-2",
            }
        ),
        "version-1",
    )
    app.dependency_overrides[get_secrets_manager] = lambda: manager
    assumed = Mock(
        return_value=AssumeRoleResult(
            access_key_id="test-access",
            secret_access_key="test-secret",
            session_token="test-session",
            expiration=(datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
            region="us-west-2",
            profile_name="test-profile",
        )
    )
    monkeypatch.setattr(assume_role_routes, "assume_role", assumed)
    identity = AsyncMock(
        return_value={
            "account_id": "123456789012",
            "role_arn": credential.scopes["role_arn"],
            "region": "us-west-2",
            "verified_at": datetime.now(UTC).isoformat(),
        }
    )
    monkeypatch.setattr("src.internal.l5_credential_routes.verify_assumed_session", identity)
    return grant, credential, request_body, permit, authorize, assumed, identity


@pytest.mark.asyncio
async def test_broker_requires_current_work_and_selected_verified_role(test_client, db_session, app, source_member, monkeypatch):
    grant, credential, body, permit, authorize, assumed, identity = await setup_broker(test_client, db_session, app, source_member, monkeypatch)
    path = "/internal/v1/l5/credential-session"
    unavailable = await test_client.post(path, json=body)
    assert unavailable.status_code == 503, unavailable.text
    assert unavailable.json()["detail"]["code"] == "work_authority_unavailable"
    assumed.assert_not_called()

    app.dependency_overrides[get_l5_work_authorizer] = lambda: authorize
    delivered = await test_client.post(path, json=body)
    assert delivered.status_code == 200, delivered.text
    assert delivered.headers["Cache-Control"] == "no-store"
    result = delivered.json()
    assert set(result) == {
        "access_key_id",
        "secret_access_key",
        "session_token",
        "expires_at",
        "provider_identity",
        "delegation_revision",
        "operation_id",
        "attempt_id",
    }
    assert result["delegation_revision"] == grant.revision
    assert (result["operation_id"], result["attempt_id"]) == (permit.operation_id, permit.attempt_id)
    assert result["provider_identity"]["role_arn"] == credential.scopes["role_arn"]
    identity.assert_awaited_once()
    assert assumed.call_count == 1
    assert assumed.call_args.kwargs["role_arn"] == credential.scopes["role_arn"]


@pytest.mark.asyncio
async def test_broker_denies_forged_connection_stale_attempt_and_revocation(test_client, db_session, app, source_member, monkeypatch):
    grant, credential, body, permit, authorize, assumed, identity = await setup_broker(test_client, db_session, app, source_member, monkeypatch)
    path = "/internal/v1/l5/credential-session"
    app.dependency_overrides[get_l5_work_authorizer] = lambda: authorize
    forged = {**body, "connection_ref": {**body["connection_ref"], "record_id": "foreign-role"}}
    rejected = await test_client.post(path, json=forged)
    assert rejected.status_code == 403
    assert "foreign-role" not in rejected.text

    async def stale(grant, body):
        return L5WorkPermit(**{**permit.__dict__, "attempt_id": "other-attempt"})

    app.dependency_overrides[get_l5_work_authorizer] = lambda: stale
    refused = await test_client.post(path, json=body)
    assert refused.status_code == 409, refused.text
    assumed.assert_not_called()

    for field in ("lease_fence", "binding_generation"):

        async def wrong_fence(grant, body):
            return L5WorkPermit(**{**permit.__dict__, field: 99})

        app.dependency_overrides[get_l5_work_authorizer] = lambda: wrong_fence
        mismatch = await test_client.post(path, json=body)
        assert mismatch.status_code == 409, mismatch.text
        assumed.assert_not_called()

    app.dependency_overrides[get_l5_work_authorizer] = lambda: authorize
    forged_source = {**body, "connection_ref": {**body["connection_ref"], "record_revision": "forged"}}
    refused_source = await test_client.post(path, json=forged_source)
    assert refused_source.status_code == 403
    assert "forged" not in refused_source.text
    assumed.assert_not_called()

    state = {"calls": 0}

    async def revoked(grant, body):
        state["calls"] += 1
        if state["calls"] == 2:
            await db_session.execute(
                update(CredentialServiceDelegation).where(CredentialServiceDelegation.id == grant.id).values(revoked_at=datetime.now(UTC))
            )
            await db_session.commit()
        return permit

    app.dependency_overrides[get_l5_work_authorizer] = lambda: revoked
    lost = await test_client.post(path, json=body)
    assert lost.status_code in {403, 409}, lost.text
    assert assumed.call_count == 1
    identity.assert_not_awaited()


@pytest.mark.asyncio
async def test_broker_does_not_return_session_revoked_after_assume(test_client, db_session, app, source_member, monkeypatch):
    grant, _, body, permit, _, assumed, identity = await setup_broker(test_client, db_session, app, source_member, monkeypatch)
    calls = 0

    async def revoke_after_assume(grant, body):
        nonlocal calls
        calls += 1
        if calls == 4:
            await db_session.execute(
                update(CredentialServiceDelegation).where(CredentialServiceDelegation.id == grant.id).values(revoked_at=datetime.now(UTC))
            )
            await db_session.commit()
        return permit

    app.dependency_overrides[get_l5_work_authorizer] = lambda: revoke_after_assume
    response = await test_client.post("/internal/v1/l5/credential-session", json=body)
    assert response.status_code == 409, response.text
    assert "test-secret" not in response.text
    assert assumed.call_count == 1
    identity.assert_awaited_once()


@pytest.mark.asyncio
async def test_selected_session_checks_exact_account_and_role(monkeypatch):
    session = SimpleNamespace(access_key_id="test-access", secret_access_key="test-secret", session_token="test-session", region="us-west-2")
    observed = []

    def get_caller_identity():
        return observed[-1]

    client = SimpleNamespace(get_caller_identity=get_caller_identity)
    monkeypatch.setattr(
        "src.internal.l5_credential_routes.boto3.Session",
        lambda **kwargs: SimpleNamespace(client=lambda service: client),
    )
    role_arn = "arn:aws:iam::123456789012:role/ADPDeployAgent"
    observed.append({"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/ADPDeployAgent/run-a"})
    verified = await verify_assumed_session(session, role_arn, "123456789012")
    assert verified["role_arn"] == role_arn
    observed.append({"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/OtherRole/run-a"})
    with pytest.raises(HTTPException) as mismatch:
        await verify_assumed_session(session, role_arn, "123456789012")
    assert mismatch.value.status_code == 403
    observed.append({"Account": "000000000000", "Arn": "arn:aws:sts::000000000000:assumed-role/ADPDeployAgent/run-a"})
    with pytest.raises(HTTPException) as wrong_account:
        await verify_assumed_session(session, role_arn, "123456789012")
    assert wrong_account.value.status_code == 403
