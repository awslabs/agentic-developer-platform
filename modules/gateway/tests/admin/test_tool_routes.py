"""Admin tool discovery and scoped, revision-checked entitlement changes."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.admin import tool_routes
from src.admin.config import ROLE_PERMISSIONS, AdminRole, Permission
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.organization import Team
from src.shared.models.tool_entitlement import ToolEntitlement


@pytest.mark.asyncio
async def test_admin_routes_require_scoped_human_and_reject_stale_or_foreign_team(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(ToolEntitlement.__table__.create)
        await connection.run_sync(Team.__table__.create)
        await connection.run_sync(AuditLog.__table__.create)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    checks = []

    async def check_permission(self, caller, permission, *, target_org_id):
        checks.append((permission, target_org_id))
        if caller.org_id != target_org_id:
            raise HTTPException(403, "wrong tenant")

    monkeypatch.setattr(tool_routes.AccessControl, "check_permission", check_permission)
    monkeypatch.setattr(
        tool_routes,
        "gateway_catalogue",
        lambda: {
            "tools": [{"name": "browser.start", "connector": "browser", "description": "Start", "credential_kinds": ["GATEWAY_IAM_ROLE"]}],
            "connectors": [],
        },
    )
    caller = SimpleNamespace(account_type="human", auth_source="jwt", org_id="tenant-one", user_id="admin-one")
    app = FastAPI()
    app.include_router(tool_routes.router)
    app.dependency_overrides[get_current_user] = lambda: caller

    async def get_session():
        async with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = get_session
    try:
        async with session_factory() as db:
            db.add_all(
                [
                    Team(id="team-x", org_id="tenant-one", department_id="d", name="X"),
                    Team(id="foreign", org_id="tenant-two", department_id="d", name="Foreign"),
                ]
            )
            await db.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            base = "/admin/tools"
            assert (await client.get(base + "/catalog", params={"tenant_id": "tenant-two"})).status_code == 403
            assert (await client.get(base + "/catalog", params={"tenant_id": "tenant-one"})).json()["tools"][0]["name"] == "browser.start"
            body = {"tenant_id": "tenant-one", "tool_name": "browser.start", "enabled": True, "max_cost_usd": "0.20", "expected_revision": 0}
            assert (await client.put(base + "/entitlements", json={**body, "team_id": "foreign"})).status_code == 404
            assert (await client.put(base + "/entitlements", json={**body, "max_cost_usd": "-1"})).status_code == 422
            assert (await client.put(base + "/entitlements", json={**body, "tool_name": "other.missing"})).status_code == 422
            saved = await client.put(base + "/entitlements", json=body)
            assert saved.status_code == 200
            assert saved.json()["revision"] == 1
            assert saved.headers["X-Admin-Operation-Id"]
            assert isinstance(saved.json()["max_cost_usd"], str)
            assert (await client.put(base + "/entitlements", json=body)).status_code == 409
            assert (await client.put(base + "/entitlements", json={**body, "team_id": "team-x", "enabled": False})).status_code == 200
            listed = (await client.get(base + "/entitlements", params={"tenant_id": "tenant-one", "team_id": "team-x"})).json()
            assert len(listed["entitlements"]) == 2
            assert isinstance(listed["entitlements"][0]["max_cost_usd"], str)
            changed = await client.put(base + "/entitlements", json={**body, "expected_revision": 1, "enabled": False})
            assert changed.status_code == 200
            assert changed.json()["revision"] == 2
            async with session_factory() as db:
                receipts = (await db.scalars(select(AuditLog))).all()
                successful = [row for row in receipts if row.event_type == "admin_update_tool_entitlement"]
                assert len(successful) == 3
                assert successful[0].details["operation_id"] == saved.headers["X-Admin-Operation-Id"]
                assert successful[0].details["target_tenant"] == "tenant-one"
            caller.account_type = "service"
            assert (await client.put(base + "/entitlements", json={**body, "expected_revision": 2})).status_code == 403
            assert checks and all(permission == Permission.TOOLS_MANAGE for permission, _ in checks)
    finally:
        await engine.dispose()
    assert Permission.TOOLS_MANAGE in ROLE_PERMISSIONS[AdminRole.ORG_ADMIN]
    assert Permission.TOOLS_MANAGE not in ROLE_PERMISSIONS[AdminRole.MEMBER]


def test_catalogue_reads_deployed_target_schemas_and_refuses_ambiguity(monkeypatch):
    monkeypatch.setenv("ADP_TOOLS_GATEWAY_ROLE_ARN", "arn:aws:iam::123456789012:role/tools")
    client = Mock()

    def paginator(name):
        if name == "list_gateways":
            return SimpleNamespace(paginate=lambda: [{"items": [{"gatewayId": "g1", "name": "adp-tools"}, {"gatewayId": "g2", "name": "other"}]}])
        return SimpleNamespace(paginate=lambda **kwargs: [{"items": [{"targetId": "t1", "status": "READY"}, {"targetId": "t2", "status": "READY"}]}])

    client.get_paginator.side_effect = paginator
    client.get_gateway.return_value = {"roleArn": "arn:aws:iam::123456789012:role/tools"}
    client.get_gateway_target.side_effect = [
        {
            "name": "browser",
            "targetConfiguration": {"mcp": {"lambda": {"toolSchema": {"inlinePayload": [{"name": "start", "description": "Open browser"}]}}}},
            "credentialProviderConfigurations": [{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
        },
        {
            "name": "github",
            "targetConfiguration": {
                "mcp": {"openApiSchema": {"inlinePayload": "paths:\n  /user:\n    get:\n      operationId: get_user\n      summary: Read profile\n"}}
            },
            "credentialProviderConfigurations": [{"credentialProviderType": "OAUTH"}],
        },
    ]
    monkeypatch.setattr(tool_routes.boto3, "client", lambda service: client)
    assert tool_routes.gateway_catalogue() == {
        "tools": [
            {"name": "browser.start", "description": "Open browser", "connector": "browser", "credential_kinds": ["GATEWAY_IAM_ROLE"]},
            {"name": "github.get_user", "description": "Read profile", "connector": "github", "credential_kinds": ["OAUTH"]},
        ],
        "connectors": [
            {"name": "browser", "credential_kinds": ["GATEWAY_IAM_ROLE"], "dynamic": False},
            {"name": "github", "credential_kinds": ["OAUTH"], "dynamic": False},
        ],
    }
    client.get_gateway.return_value = {"roleArn": "another-role"}
    with pytest.raises(HTTPException) as error:
        tool_routes.gateway_catalogue()
    assert error.value.status_code == 503
