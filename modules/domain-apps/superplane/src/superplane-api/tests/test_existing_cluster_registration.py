"""Registration stays closed until the real external-target adapter is installed."""

import uuid

import pytest
from app.middleware.auth import create_access_token
from app.schemas.existing_cluster_registration import ExistingClusterRegistrationRequest
from pydantic import ValidationError


def registration_request(**changes):
    values = {
        "operation_id": str(uuid.uuid4()),
        "name": "external-inference",
        "product_id": "example-product",
        "credential_reference_id": str(uuid.uuid4()),
        "aws_account_id": "123456789012",
        "region": "us-east-1",
        "cluster_name": "example-workload-cluster",
        "namespace": "inference",
    }
    values.update(changes)
    return values


@pytest.mark.parametrize(
    "change",
    [
        {"namespace": "default"},
        {"namespace": "kube-system"},
        {"namespace": "UPPER"},
        {"aws_account_id": "123"},
        {"cluster_name": "bad/cluster"},
        {"role_arn": "arn:aws:iam::123456789012:role/untrusted"},
        {"endpoint": "https://example.invalid"},
    ],
)
def test_request_rejects_reserved_targets_and_identity_overrides(change):
    with pytest.raises(ValidationError):
        ExistingClusterRegistrationRequest.model_validate(
            registration_request(**change)
        )


def test_request_preserves_optional_project_and_cross_region_target():
    request = ExistingClusterRegistrationRequest.model_validate(
        registration_request(project_id="example-base-project", region="eu-west-1")
    )
    assert request.project_id == "example-base-project"
    assert request.region == "eu-west-1"


def test_registration_requires_organization_administrator():
    from app.endpoint_inventory import Scope, classify
    from superplane_auth.policy import Permission

    _, authority = classify("POST", "/workspaces/register-existing-cluster")
    assert authority == (Scope.ORGANIZATION, Permission.ADMINISTER)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,status,code",
    [
        ("authority", 403, "registration_authority_denied"),
        ("missing_bearer", 401, "authentication_required"),
        ("product", 403, "product_access_denied"),
        ("provider", 422, "target_access_denied"),
        ("runtime", 503, "execution_profile_unavailable"),
    ],
)
async def test_registration_route_reports_denial_at_the_failing_boundary(
    monkeypatch, failure, status, code
):
    from types import SimpleNamespace

    from app.adapters import product_aws_session
    from app.middleware.auth import get_current_org
    from app.routers import onboarding
    from app.services import existing_cluster_target, registration_authority
    from fastapi import Depends, FastAPI
    from app.management import enforce_management_surface
    from httpx import ASGITransport, AsyncClient

    from tests.conftest import async_session_test

    organization_id = uuid.uuid4()
    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", "true")
    application = FastAPI(dependencies=[Depends(enforce_management_surface)])
    application.include_router(onboarding.router)
    application.dependency_overrides[get_current_org] = lambda: organization_id

    @application.middleware("http")
    async def set_caller(request, call_next):
        request.state.caller = SimpleNamespace(
            principal=SimpleNamespace(account_type="human")
        )
        return await call_next(request)

    calls = []

    async def authority(*_):
        calls.append("authority")
        if failure == "authority":
            raise product_aws_session.refusal(
                403, "registration_authority_denied", "Current grant required"
            )

    async def broker(token, body):
        calls.append("product")
        if token is None:
            raise product_aws_session.refusal(
                401, "authentication_required", "Bearer login is required"
            )
        if failure == "product":
            raise product_aws_session.refusal(
                403, "product_access_denied", "Product access denied"
            )
        return (
            "base-project",
            {"scopes": {"role_arn": "fixture"}},
            {"session_token": "secret-fixture"},
        )

    async def inspect(*_):
        calls.append("provider")
        if failure == "provider":
            raise product_aws_session.refusal(
                422, "target_access_denied", "Target access denied"
            )
        return {"namespace_uid": "uid"}

    monkeypatch.setattr(onboarding, "async_session_factory", async_session_test)
    monkeypatch.setattr(
        onboarding,
        "policy_for",
        lambda *_: SimpleNamespace(
            permitted_target_accounts={"123456789012"},
            permitted_regions={"us-east-1"},
        ),
    )
    monkeypatch.setattr(
        registration_authority, "require_registration_authority", authority
    )
    monkeypatch.setattr(product_aws_session, "product_session", broker)
    monkeypatch.setattr(existing_cluster_target, "inspect_existing_target", inspect)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(
            "/workspaces/register-existing-cluster",
            json=registration_request(),
            headers={}
            if failure == "missing_bearer"
            else {"Authorization": "Bearer offline"},
        )
    assert response.status_code == status
    details = response.json()
    checks = details["detail"].pop("checks")
    if failure == "runtime":
        from datetime import datetime

        assert len(checks) == 1
        assert checks[0]["name"] == "registration_authority"
        assert checks[0]["passed"] is False
        assert datetime.fromisoformat(checks[0]["checked_at"]).tzinfo is not None
    else:
        assert checks == []
    assert details == {
        "detail": {
            "code": code,
            "message": {
                "authority": "Current grant required",
                "missing_bearer": "Bearer login is required",
                "product": "Product access denied",
                "provider": "Target access denied",
                "runtime": "External target execution binding is not installed",
            }[failure],
        }
    }
    assert calls == [
        "authority",
        *([] if failure == "authority" else ["product"]),
        *(
            []
            if failure in {"authority", "missing_bearer", "product"}
            else ["provider"]
        ),
    ]
    assert "secret-fixture" not in response.text


@pytest.mark.asyncio
async def test_registration_route_normalizes_login_and_input_errors_without_echoing_secrets():
    from app.middleware.auth import get_current_org
    from app.routers import onboarding
    from fastapi import FastAPI, HTTPException
    from httpx import ASGITransport, AsyncClient

    application = FastAPI()
    application.include_router(onboarding.router)
    application.dependency_overrides[get_current_org] = lambda: uuid.uuid4()

    def require_login():
        raise HTTPException(
            401, "invalid bearer", headers={"WWW-Authenticate": "Bearer"}
        )

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        invalid = await client.post(
            "/workspaces/register-existing-cluster",
            json=registration_request(namespace="default", secret="do-not-print"),
        )
        application.dependency_overrides[get_current_org] = require_login
        denied = await client.post(
            "/workspaces/register-existing-cluster", json=registration_request()
        )
    assert invalid.status_code == 422
    assert invalid.json() == {
        "detail": {
            "code": "registration_input_invalid",
            "message": "Registration inputs are invalid",
            "checks": [],
        }
    }
    assert "do-not-print" not in invalid.text
    assert denied.status_code == 401
    assert denied.headers["www-authenticate"] == "Bearer"
    assert denied.json()["detail"] == {
        "code": "authentication_required",
        "message": "Registration request was refused",
        "checks": [],
    }


@pytest.mark.asyncio
async def test_route_refuses_uninstalled_runtime_without_creating_rows(client):
    from app.models.workspace import Workspace
    from sqlalchemy import select

    from tests.conftest import async_session_test

    payload = registration_request()
    assert (
        await client.post("/workspaces/register-existing-cluster", json=payload)
    ).status_code == 401
    token, _ = create_access_token(uuid.uuid4())
    headers = {"Authorization": f"Bearer {token}"}
    invalid = await client.post(
        "/workspaces/register-existing-cluster",
        json={**payload, "namespace": "default"},
        headers=headers,
    )
    assert invalid.status_code == 422
    response = await client.post(
        "/workspaces/register-existing-cluster", json=payload, headers=headers
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "registration_authority_unavailable"
    async with async_session_test() as session:
        assert (await session.scalars(select(Workspace))).all() == []


@pytest.mark.asyncio
async def test_route_checks_policy_before_broker_and_target_before_readiness(
    monkeypatch,
):
    from types import SimpleNamespace

    from app.adapters import product_aws_session
    from app.middleware.auth import get_current_org
    from app.routers import onboarding
    from app.services import existing_cluster_target, registration_authority
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from tests.conftest import async_session_test

    organization_id = uuid.uuid4()
    application = FastAPI()
    application.include_router(onboarding.router)
    application.dependency_overrides[get_current_org] = lambda: organization_id

    @application.middleware("http")
    async def set_caller(request, call_next):
        request.state.caller = SimpleNamespace(
            principal=SimpleNamespace(account_type="human")
        )
        return await call_next(request)

    policy = SimpleNamespace(
        permitted_target_accounts={"123456789012"},
        permitted_regions={"eu-west-1"},
    )
    monkeypatch.setattr(onboarding, "policy_for", lambda org_id: policy)
    monkeypatch.setattr(onboarding, "async_session_factory", async_session_test)
    calls = []

    async def authority(request, org_id, caller):
        calls.append(("authority", org_id))

    monkeypatch.setattr(
        registration_authority, "require_registration_authority", authority
    )

    async def broker(token, body):
        calls.append(("broker", token))
        return (
            "base-project",
            {"scopes": {"role_arn": "role"}},
            {"session_token": "fake"},
        )

    async def target(body, connection, session):
        calls.append(("target", body.cluster_name))
        return {"namespace_uid": "namespace-uid"}

    monkeypatch.setattr(product_aws_session, "product_session", broker)
    monkeypatch.setattr(existing_cluster_target, "inspect_existing_target", target)
    headers = {"Authorization": "Bearer fixture-token"}
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        payload = registration_request(region="eu-west-1")
        denied = await client.post(
            "/workspaces/register-existing-cluster",
            json={**payload, "aws_account_id": "000000000000"},
            headers=headers,
        )
        assert denied.status_code == 403
        assert calls == [("authority", organization_id)]
        response = await client.post(
            "/workspaces/register-existing-cluster", json=payload, headers=headers
        )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "execution_profile_unavailable"
    assert calls == [
        ("authority", organization_id),
        ("authority", organization_id),
        ("broker", "Bearer fixture-token"),
        ("target", "example-workload-cluster"),
    ]


@pytest.mark.asyncio
async def test_route_pins_existing_receipt_and_rejects_changed_request_before_gateway(
    monkeypatch,
):
    from app.adapters import product_aws_session
    from app.middleware.auth import get_current_org
    from app.routers import onboarding
    from app.services import existing_cluster_target, registration_authority
    from app.services.existing_cluster_registration import commit_existing_cluster
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from tests.conftest import async_session_test
    from tests.test_existing_cluster_registration_writer import (
        CONNECTION,
        TARGET,
        authority,
        request,
    )

    org_id, caller = await authority()
    original = request()
    async with async_session_test() as db:
        await commit_existing_cluster(
            db, org_id, caller, original, "original-base", CONNECTION, TARGET
        )

    application = FastAPI()
    application.include_router(onboarding.router)
    application.dependency_overrides[get_current_org] = lambda: org_id

    @application.middleware("http")
    async def set_caller(request, call_next):
        request.state.caller = caller
        return await call_next(request)

    async def authorized(*args):
        pass

    async def inspect(*args):
        return TARGET

    calls = []

    async def broker(token, body):
        calls.append((token, body.project_id))
        return body.project_id, CONNECTION, {"session_token": "offline"}

    monkeypatch.setattr(
        registration_authority, "require_registration_authority", authorized
    )
    monkeypatch.setattr(onboarding, "async_session_factory", async_session_test)
    monkeypatch.setattr(
        onboarding,
        "policy_for",
        lambda *_: type(
            "Policy",
            (),
            {
                "permitted_target_accounts": {original.aws_account_id},
                "permitted_regions": {original.region},
            },
        )(),
    )
    monkeypatch.setattr(product_aws_session, "product_session", broker)
    monkeypatch.setattr(existing_cluster_target, "inspect_existing_target", inspect)
    payload = original.model_dump(mode="json")
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        changed = await client.post(
            "/workspaces/register-existing-cluster",
            json={**payload, "namespace": "other-namespace"},
            headers={"Authorization": "Bearer offline"},
        )
        assert changed.status_code == 409
        assert calls == []
        replay = await client.post(
            "/workspaces/register-existing-cluster",
            json=payload,
            headers={"Authorization": "Bearer offline"},
        )
    assert replay.status_code == 503
    assert replay.json()["detail"]["code"] == "execution_profile_unavailable"
    assert calls == [("Bearer offline", "original-base")]


@pytest.mark.asyncio
async def test_native_controller_route_uses_profile_scope_and_retains_readiness(
    monkeypatch,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from fastapi import HTTPException, Response
    from app.config import settings
    from app.adapters import product_aws_session
    from app.routers import onboarding
    from app.schemas.existing_cluster_registration import (
        ExistingClusterRegistrationRequest,
    )
    from app.services import (
        existing_cluster_target,
        registration_authority,
        registration_readiness,
        registration_target_policy,
    )
    from tests.conftest import async_session_test

    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-controller")
    monkeypatch.setattr(settings, "superplane_lifecycle_config_file", "")
    monkeypatch.setattr(onboarding, "async_session_factory", async_session_test)

    def lifecycle_must_not_be_used(*args):
        raise AssertionError(
            "controller registration cannot depend on lifecycle infrastructure"
        )

    monkeypatch.setattr(onboarding, "policy_for", lifecycle_must_not_be_used)
    monkeypatch.setattr(
        registration_authority, "require_registration_authority", AsyncMock()
    )
    monkeypatch.setattr(
        product_aws_session,
        "product_session",
        AsyncMock(return_value=("base-project", {"scopes": {"role_arn": "role"}}, {})),
    )
    target = AsyncMock(return_value={"namespace_uid": "uid"})
    monkeypatch.setattr(existing_cluster_target, "inspect_existing_target", target)
    calls = []

    def profile_scope(org, adp_org, operation, binding):
        target.assert_awaited_once()
        calls.append((org, adp_org, operation, binding))

    monkeypatch.setattr(
        registration_target_policy, "require_registered_target_policy", profile_scope
    )
    readiness = AsyncMock(
        return_value={"available": False, "missing": ["installed_worker"]}
    )
    monkeypatch.setattr(
        registration_readiness, "probe_registration_readiness", readiness
    )
    caller = SimpleNamespace(
        principal=SimpleNamespace(account_type="human"), source_org_id="aws-e"
    )
    req = SimpleNamespace(
        state=SimpleNamespace(caller=caller),
        app=SimpleNamespace(state=SimpleNamespace()),
        headers={"authorization": "Bearer fixture"},
    )
    body = ExistingClusterRegistrationRequest.model_validate(registration_request())
    with pytest.raises(HTTPException) as error:
        await onboarding.register_existing_cluster(body, req, Response(), uuid.uuid4())
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "execution_profile_unavailable"
    assert len(calls) == 1 and calls[0][1] == "aws-e"
    readiness.assert_awaited_once()
