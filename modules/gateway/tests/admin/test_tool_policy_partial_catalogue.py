"""Add a live tool without rewriting unavailable grants or consent."""

import copy
import time
from decimal import Decimal
from types import SimpleNamespace

import boto3
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from moto import mock_aws

from src.admin import tool_routes
from src.agentauth.routes import get_agent_runtime
from src.auth import native_credential_authority as authority
from src.auth import vault_routes
from src.auth.dependencies import get_current_user
from src.auth.middleware import get_current_user_context
from src.internal.tools_platform import PLATFORM_TOOL_NAMES
from src.internal.tools_policy import ToolsPolicyStore
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.tool_entitlement import ToolEntitlement
from tests.auth.test_native_credentials_sqlite import native  # noqa: F401


@pytest.fixture
async def policy_api(native, monkeypatch):  # noqa: F811
    missing = [f"atlassian.operation_{i}" for i in range(6)] + [f"knowledge.operation_{i}" for i in range(6)]
    available = [f"browser.operation_{i}" for i in range(12)]
    previous = missing + available
    platform = sorted(PLATFORM_TOOL_NAMES)
    new_tool = "credentials.materialize"

    def schema(name):
        return {"name": name, "description": name, "inputSchema": {"type": "object", "additionalProperties": False}}

    catalog = {"tools": [schema(name) for name in available + platform + [new_tool]], "connectors": []}
    cached = [{**schema(name), "name": name.replace(".", "___", 1)} for name in previous]
    monkeypatch.setattr(tool_routes, "tool_catalogue", lambda: copy.deepcopy(catalog))

    async def permission(self, caller, required, *, target_org_id):
        if caller.org_id != target_org_id:
            raise HTTPException(403, "wrong tenant")

    monkeypatch.setattr(tool_routes.AccessControl, "check_permission", permission)
    async with native.engine.begin() as connection:
        await connection.run_sync(AuditLog.__table__.create)
    async with native.factory() as db, db.begin():
        db.add_all(ToolEntitlement(org_id="tenant", team_id="", tool_name=name, enabled=True) for name in previous + platform)
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name="us-east-1")
        ddb.create_table(
            TableName="authority",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in ("pk", "sk")],
            BillingMode="PAY_PER_REQUEST",
        )
        store = ToolsPolicyStore(table_name="authority", client=ddb)
        store.put_allowed(
            tenant_id="tenant",
            owner_id="owner",
            allowed_tools=previous,
            tool_max_cost_usd=dict.fromkeys(previous, Decimal("0.20")),
            catalog=cached,
            expected_revision=0,
        )
        store.put_consent(
            tenant_id="tenant",
            owner_id="owner",
            allowed_tools=previous,
            consented_tools=previous + platform,
            previous_consent=[],
            expected_revision=1,
        )
        runtime = SimpleNamespace(store=SimpleNamespace(table="authority", client=ddb))
        caller = SimpleNamespace(account_type="human", auth_source="jwt", org_id="tenant", user_id="owner", cognito_username="owner@example.test")
        app = FastAPI()
        app.include_router(tool_routes.router)
        app.include_router(vault_routes.router)
        app.dependency_overrides[get_current_user] = lambda: caller
        app.dependency_overrides[get_current_user_context] = lambda: caller
        app.dependency_overrides[get_agent_runtime] = lambda: runtime

        async def session():
            async with native.factory() as db:
                yield db

        app.dependency_overrides[get_db] = session
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield SimpleNamespace(
                client=client,
                store=store,
                native=native,
                missing=missing,
                previous=previous,
                platform=platform,
                new_tool=new_tool,
                catalog=catalog,
                cached=cached,
                path="/admin/tools/users/owner/policy",
                body={
                    "tenant_id": "tenant",
                    "allowed_tools": previous + [new_tool],
                    "tool_max_cost_usd": dict.fromkeys(previous + [new_tool], "0.20"),
                    "expected_revision": 2,
                },
            )


async def test_partial_catalogue_preserves_grants_then_owner_consents_and_native_authority_passes(policy_api):
    p = policy_api
    response = await p.client.put(p.path, json=p.body)
    assert response.status_code == 200, response.text
    saved = p.store.get(tenant_id="tenant", owner_id="owner")
    assert saved["revision"] == 3
    assert saved["allowed_tools"] == p.previous + [p.new_tool]
    assert saved["consented_tools"] == p.previous + p.platform
    assert saved["tool_max_cost_usd"] == dict.fromkeys(p.previous + [p.new_tool], Decimal("0.20"))
    assert [tool for tool in saved["catalog"] if tool["name"].startswith(("atlassian___", "knowledge___"))] == p.cached[:12]
    # Stored schemas remain metadata only: discovery must not resurrect missing tools.
    discovered = await p.client.get("/admin/tools/catalog", params={"tenant_id": "tenant"})
    assert not set(p.missing) & {tool["name"] for tool in discovered.json()["tools"]}
    providers = SimpleNamespace(policy=lambda tenant, owner: p.store.get(tenant_id=tenant, owner_id=owner))
    actor = authority.NativeActor("subject-owner", "tenant", "native-client", "session", int(time.time()) + 300, "offline")

    async def current():
        async with p.native.factory() as db:
            return await authority.current_authority(
                db,
                actor=actor,
                providers=providers,
                credential_id="credential",
                operation="materialize",
                service="ssh",
                label="test",
            )

    with pytest.raises(HTTPException):
        await current()  # Admin permission does not imply owner consent.
    consent = {"consented_tools": p.previous + p.platform + [p.new_tool], "expected_revision": 3}
    response = await p.client.put("/auth/tools/consent", json=consent)
    assert response.status_code == 200, response.text
    assert response.json()["consented_tools"] == consent["consented_tools"]
    user, credential, revision = await current()
    assert (user.id, credential.id, revision) == ("owner", "credential", "4")
    assert p.native.providers.effects == []
    assert (await p.client.put("/auth/tools/consent", json=consent)).status_code == 409


@pytest.mark.parametrize("change", ["new_unknown", "raise_cost", "lower_cost", "stale", "schema_in_body"])
async def test_partial_catalogue_refuses_new_or_changed_unknown_grants(policy_api, change):
    p = policy_api
    before = p.store.get(tenant_id="tenant", owner_id="owner")
    body = copy.deepcopy(p.body)
    if change == "new_unknown":
        body["allowed_tools"].append("unknown.new_tool")
        body["tool_max_cost_usd"]["unknown.new_tool"] = "0.20"
    elif change in {"raise_cost", "lower_cost"}:
        body["tool_max_cost_usd"][p.missing[0]] = "0.30" if change == "raise_cost" else "0.10"
    elif change == "stale":
        body["expected_revision"] = 1
    else:
        body["catalog"] = [{"name": "unknown___new_tool", "inputSchema": {}}]
    response = await p.client.put(p.path, json=body)
    assert response.status_code == (409 if change == "stale" else 422), response.text
    assert p.store.get(tenant_id="tenant", owner_id="owner") == before


async def test_partial_catalogue_allows_revoking_unavailable_grant(policy_api):
    p = policy_api
    body = copy.deepcopy(p.body)
    removed = p.missing[0]
    body["allowed_tools"].remove(removed)
    del body["tool_max_cost_usd"][removed]
    response = await p.client.put(p.path, json=body)
    assert response.status_code == 200, response.text
    saved = p.store.get(tenant_id="tenant", owner_id="owner")
    assert removed not in saved["consented_tools"]
    assert removed.replace(".", "___", 1) not in {tool["name"] for tool in saved["catalog"]}


async def test_concurrent_owner_consent_is_not_overwritten(policy_api, monkeypatch):
    p = policy_api

    async def refresh(request, loader):
        p.store.put_consent(
            tenant_id="tenant",
            owner_id="owner",
            allowed_tools=p.previous,
            consented_tools=p.platform,
            previous_consent=p.previous + p.platform,
            expected_revision=2,
        )
        return p.catalog

    monkeypatch.setattr(tool_routes, "refreshed_tool_catalogue", refresh)
    response = await p.client.put(p.path, json=p.body)
    assert response.status_code == 409
    saved = p.store.get(tenant_id="tenant", owner_id="owner")
    assert saved["allowed_tools"] == p.previous
    assert saved["consented_tools"] == p.platform
    assert saved["revision"] == 3
