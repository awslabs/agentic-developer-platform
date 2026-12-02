"""Registration rechecks domain authority before using Product credentials."""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from app.current_identity import CurrentIdentity, IdentityUnavailable
from app.middleware.auth import get_current_org
from app.models.organization import Organization
from app.models.organization_grant import OrganizationGrantRecord
from app.routers import onboarding
from app.services import registration_authority
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from tests.conftest import async_session_test
from tests.test_existing_cluster_registration import registration_request


class Reader:
    def __init__(self, *, active=True, unavailable=False):
        self.active = active
        self.unavailable = unavailable

    async def read(self, *, subject, principal_type, adp_org_id):
        if self.unavailable:
            raise IdentityUnavailable("offline provider failure")
        return CurrentIdentity(
            subject=subject,
            principal_type=principal_type,
            adp_org_id=adp_org_id,
            membership_id="current-member",
            active=self.active,
            enabled=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        ("unbound", 403, "registration_authority_denied"),
        ("tenant_switch", 403, "registration_authority_denied"),
        ("claimed_org", 403, "registration_authority_denied"),
        ("revoked_admin", 403, "registration_authority_denied"),
        ("non_admin", 403, "registration_authority_denied"),
        ("revoked_member", 403, "registration_authority_denied"),
        ("changed_membership", 403, "registration_authority_denied"),
        ("unavailable_member", 503, "registration_authority_unavailable"),
    ],
)
async def test_route_denies_before_gateway_session_when_authority_changes(
    monkeypatch, failure, status, code
):
    org_id = uuid.uuid4()
    source_org = "fictional-tenant"
    application = FastAPI()
    application.include_router(onboarding.router)
    application.dependency_overrides[get_current_org] = lambda: org_id
    application.state.current_identity_reader = Reader(
        active=failure != "revoked_member", unavailable=failure == "unavailable_member"
    )
    monkeypatch.setattr(
        registration_authority, "async_session_factory", async_session_test
    )
    async with async_session_test() as db:
        db.add(
            Organization(
                id=org_id,
                name="fictional-tenant",
                adp_org_id="other-tenant" if failure == "unbound" else source_org,
            )
        )
        db.add(
            OrganizationGrantRecord(
                org_id=org_id,
                principal="fictional-human",
                principal_type="human",
                permissions="organization:read"
                if failure == "non_admin"
                else "organization:administer",
                granted_by="fictional-human",
            )
        )
        await db.commit()
        if failure == "revoked_admin":
            grant = (await db.scalars(select(OrganizationGrantRecord))).one()
            from datetime import UTC, datetime

            grant.revoked_at = datetime.now(UTC)
            await db.commit()

    @application.middleware("http")
    async def verified_caller(request, call_next):
        request.state.caller = SimpleNamespace(
            principal=SimpleNamespace(
                account_type="human",
                subject="fictional-human",
                org_id=str(uuid.uuid4()) if failure == "claimed_org" else str(org_id),
            ),
            source_org_id="other-tenant" if failure == "tenant_switch" else source_org,
            identity_evidence="stale-member"
            if failure == "changed_membership"
            else "current-member",
        )
        return await call_next(request)

    async def never_broker(*args):
        raise AssertionError("denied registration requested Product credentials")

    from app.adapters import product_aws_session

    monkeypatch.setattr(product_aws_session, "product_session", never_broker)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(
            "/workspaces/register-existing-cluster",
            json=registration_request(),
            headers={"Authorization": "Bearer offline"},
        )
    assert response.status_code == status
    assert response.json()["detail"]["code"] == code


@pytest.mark.asyncio
async def test_authorized_caller_reaches_product_session_without_forwarding_tenant_override(
    monkeypatch,
):
    org_id = uuid.uuid4()
    application = FastAPI()
    application.include_router(onboarding.router)
    application.dependency_overrides[get_current_org] = lambda: org_id
    application.state.current_identity_reader = Reader()
    monkeypatch.setattr(
        registration_authority, "async_session_factory", async_session_test
    )
    async with async_session_test() as db:
        db.add(
            Organization(
                id=org_id, name="fictional-tenant", adp_org_id="fictional-tenant"
            )
        )
        db.add(
            OrganizationGrantRecord(
                org_id=org_id,
                principal="fictional-human",
                principal_type="human",
                permissions="organization:administer",
                granted_by="fictional-human",
            )
        )
        await db.commit()

    @application.middleware("http")
    async def verified_caller(request, call_next):
        request.state.caller = SimpleNamespace(
            principal=SimpleNamespace(
                account_type="human",
                subject="fictional-human",
                org_id=str(org_id),
            ),
            source_org_id="fictional-tenant",
            identity_evidence="current-member",
        )
        return await call_next(request)

    policy = SimpleNamespace(
        permitted_target_accounts={"123456789012"},
        permitted_regions={"us-east-1"},
    )
    monkeypatch.setattr(onboarding, "policy_for", lambda *_: policy)
    monkeypatch.setattr(onboarding, "async_session_factory", async_session_test)
    from app.adapters import product_aws_session
    from app.services import existing_cluster_target

    calls = []

    async def broker(token, body):
        calls.append(token)
        return (
            "base",
            {"scopes": {"role_arn": "arn:aws:iam::123456789012:role/existing-eks"}},
            {},
        )

    async def target(*args):
        return {"namespace_uid": "offline"}

    monkeypatch.setattr(product_aws_session, "product_session", broker)
    monkeypatch.setattr(existing_cluster_target, "inspect_existing_target", target)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(
            "/workspaces/register-existing-cluster",
            json=registration_request(),
            headers={
                "Authorization": "Bearer offline",
                "X-Agent-OrgId": "other-tenant",
            },
        )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "execution_profile_unavailable"
    assert calls == ["Bearer offline"]


@pytest.mark.asyncio
async def test_unreadable_organization_grant_refuses_before_identity_or_credentials(
    monkeypatch,
):
    @asynccontextmanager
    async def unavailable_database():
        raise SQLAlchemyError("offline database failure")
        yield

    monkeypatch.setattr(
        registration_authority, "async_session_factory", unavailable_database
    )
    org_id = uuid.uuid4()
    caller = SimpleNamespace(
        principal=SimpleNamespace(
            account_type="human",
            subject="fictional-human",
            org_id=str(org_id),
        ),
        source_org_id="fictional-tenant",
        identity_evidence="current-member",
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        await registration_authority.require_registration_authority(
            request, org_id, caller
        )
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "registration_authority_unavailable"
