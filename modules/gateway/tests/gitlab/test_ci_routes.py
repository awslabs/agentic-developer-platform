from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from src.gitlab import ci_config, ci_routes
from src.gitlab.ci_identity import claims_identity
from src.products.models import Product
from src.shared.database import get_db
from tests.gitlab.test_ci_identity import INSTANCE, claims


@pytest.fixture
def authority(monkeypatch):
    job = claims_identity(claims(), INSTANCE)
    binding = SimpleNamespace(instance=INSTANCE, project_id=12, repo="group/repository", adp_project_id="adp-project", agent_user_id=99)
    owner = SimpleNamespace(id="owner", team_id="team")
    credential = SimpleNamespace(id="connection", user_id="owner")
    target = SimpleNamespace(id="target", generation=1, credential_id="connection", namespace="123456789012", native_id="us-east-1")
    relation = SimpleNamespace(id="relation", product_id="product", relationship_revision=1)
    environment = {"name": "Dev", "resource_id": "resource", "environment_class": "development"}
    product = Product(tenant_id="tenant", id="product", lifecycle_status="active", profile_configuration={})
    monkeypatch.setattr(ci_config, "verified_connection_evidence", lambda credential: ("attempt", "version", "digest", "verified-at"))
    grant = dict(
        subject="login",
        authorized_by="owner",
        binding_id="target",
        credential_id="connection",
        authority=ci_config.authority_snapshot(target, relation, credential, environment),
    )
    product.profile_configuration = {"gitlab_ci": {"grants": {"dev": grant}}}
    db = SimpleNamespace(get=AsyncMock(return_value=product))
    monkeypatch.setattr(ci_routes, "registered", AsyncMock(return_value=binding))
    monkeypatch.setattr(ci_routes, "resolve_project", AsyncMock(return_value=(product, relation, None)))
    monkeypatch.setattr(ci_routes, "resolve_product", AsyncMock())
    monkeypatch.setattr(ci_routes, "verify_job", AsyncMock())
    monkeypatch.setattr(ci_routes, "tenant_member_principal", AsyncMock(return_value=owner))
    monkeypatch.setattr(ci_routes, "require_product_access", AsyncMock())
    monkeypatch.setattr(ci_routes, "desired_members", AsyncMock(return_value={"login": {"subject": "login", "access_level": 40}}))
    monkeypatch.setattr(ci_routes, "catalogue", AsyncMock(return_value=[]))
    monkeypatch.setattr(ci_routes, "candidates", AsyncMock(return_value={"dev": (environment, [(target, relation, credential)])}))
    return SimpleNamespace(
        job=job,
        binding=binding,
        owner=owner,
        credential=credential,
        target=target,
        relation=relation,
        environment=environment,
        product=product,
        grant=grant,
        db=db,
    )


async def test_aws_resolves_exact_product_environment_and_rechecks_native_job(authority):
    a = authority
    result = await ci_routes.authorize(a.db, a.job)
    assert result[3] is a.credential and result[4] is a.owner and result[5] is a.target
    ci_routes.verify_job.assert_awaited_once_with(a.binding, a.job, protected=True)
    ci_routes.resolve_product.assert_awaited_once_with(a.db, a.binding, str(a.job.user_id))


async def test_shared_product_connection_and_owner_revocation(authority):
    a = authority
    a.product.owner_user_id = "owner"
    a.credential.user_id, a.credential.product_id = None, "product"
    assert (await ci_routes.authorize(a.db, a.job))[3] is a.credential
    a.product.owner_user_id = "new-owner"
    with pytest.raises(HTTPException):
        await ci_routes.authorize(a.db, a.job)


@pytest.mark.parametrize("change", ["grant", "name", "owner", "connection", "relationship", "member", "stopped"])
async def test_refresh_refuses_revoked_or_changed_authority(authority, monkeypatch, change):
    a = authority
    await ci_routes.authorize(a.db, a.job)
    if change == "grant":
        a.product.profile_configuration = {}
    elif change == "name":
        a.environment["name"] = "Production"
    elif change == "owner":
        a.credential.user_id = "someone-else"
    elif change == "connection":
        a.target.credential_id = "another-connection"
    elif change == "relationship":
        a.relation.product_id = "another-product"
    elif change == "member":
        monkeypatch.setattr(ci_routes, "desired_members", AsyncMock(return_value={}))
    else:
        monkeypatch.setattr(ci_routes, "verify_job", AsyncMock(side_effect=HTTPException(403)))
    with pytest.raises(HTTPException):
        await ci_routes.authorize(a.db, a.job)


async def test_public_endpoint_rejects_body_authority_and_returns_only_nonsecret_context(authority, monkeypatch):
    a = authority
    monkeypatch.setattr(ci_routes, "identity", AsyncMock(return_value=a.job))
    app = FastAPI()
    app.include_router(ci_routes.router)
    app.dependency_overrides[get_db] = lambda: a.db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://gateway.test") as client:
        for extra in ({"product_id": "other"}, {"role_arn": "arbitrary"}, {"environment": "Production"}):
            assert (await client.post("/gitlab/ci/aws", json=extra)).status_code == 422
        response = await client.post("/gitlab/ci/context", json={"aws": True})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json()["product_id"] == "product" and response.json()["aws_region"] == "us-east-1"
        assert "SecretAccessKey" not in response.text and "connection" not in response.text
