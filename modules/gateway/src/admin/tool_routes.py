"""Tenant tool catalogue and explicit tenant/team entitlements."""

from __future__ import annotations

import os
import re
from decimal import Decimal

import boto3
import yaml
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.admin.access_control import AccessControl
from src.admin.audit import write_admin_audit
from src.admin.audit_operation import AuditedAdminRoute, mark_admin_effects
from src.admin.config import Permission
from src.agentauth.task_tool_policy import TOOL_PATTERN
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.models.organization import Team
from src.shared.models.tool_entitlement import ToolEntitlement
from src.shared.schemas.auth import TokenContext

router = APIRouter(route_class=AuditedAdminRoute, prefix="/admin/tools", tags=["admin-tools"])


class EntitlementWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=255)
    team_id: str | None = Field(default=None, min_length=1, max_length=255)
    tool_name: str = Field(pattern=TOOL_PATTERN)
    enabled: bool
    max_cost_usd: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=6)
    expected_revision: int = Field(ge=0)


async def authorize(db: AsyncSession, user: TokenContext, tenant_id: str) -> None:
    if user.account_type != "human" or user.auth_source != "jwt":
        raise HTTPException(403, "Tool administration requires a human administrator")
    await AccessControl(db).check_permission(user, Permission.TOOLS_MANAGE, target_org_id=tenant_id)


def gateway_catalogue() -> dict:
    """Read tools from the configured gateway's control-plane target schemas."""
    role = os.environ.get("ADP_TOOLS_GATEWAY_ROLE_ARN")
    if not role:
        raise HTTPException(503, "tool catalogue unavailable")
    try:
        control = boto3.client("bedrock-agentcore-control")
        gateways = control.get_paginator("list_gateways").paginate()
        matching = [
            gateway["gatewayId"]
            for page in gateways
            for gateway in page["items"]
            if gateway.get("name") == "adp-tools" and control.get_gateway(gatewayIdentifier=gateway["gatewayId"]).get("roleArn") == role
        ]
        if len(matching) != 1:
            raise ValueError("gateway identity is unavailable or ambiguous")
        targets = control.get_paginator("list_gateway_targets").paginate(gatewayIdentifier=matching[0])
        catalogue = []
        connectors = []
        for page in targets:
            for target in page["items"]:
                if target.get("status") != "READY":
                    continue
                detail = control.get_gateway_target(gatewayIdentifier=matching[0], targetId=target["targetId"])
                name = detail["name"]
                if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", name):
                    raise ValueError("invalid gateway target")
                mcp = detail["targetConfiguration"]["mcp"]
                if "lambda" in mcp:
                    operations = [(entry["name"], entry.get("description", "")) for entry in mcp["lambda"]["toolSchema"]["inlinePayload"]]
                elif "openApiSchema" in mcp:
                    spec = yaml.safe_load(mcp["openApiSchema"]["inlinePayload"])
                    operations = [
                        (action["operationId"], action.get("description") or action.get("summary", ""))
                        for path in spec["paths"].values()
                        for method, action in path.items()
                        if method.lower() in {"get", "post", "put", "patch", "delete"}
                    ]
                elif "mcpServer" in mcp:
                    operations = []
                else:
                    raise ValueError("unsupported gateway target")
                credential_kinds = sorted({config["credentialProviderType"] for config in detail.get("credentialProviderConfigurations", [])})
                connectors.append({"name": name, "credential_kinds": credential_kinds, "dynamic": "mcpServer" in mcp})
                for operation, description in operations:
                    tool = f"{name.replace('-', '_')}.{operation}"
                    if not re.fullmatch(TOOL_PATTERN, tool):
                        raise ValueError("invalid gateway tool")
                    catalogue.append({"name": tool, "description": description, "connector": name, "credential_kinds": credential_kinds})
        if len(catalogue) > 256 or len({entry["name"] for entry in catalogue}) != len(catalogue):
            raise ValueError("duplicate or oversized gateway catalogue")
        return {"tools": sorted(catalogue, key=lambda entry: entry["name"]), "connectors": sorted(connectors, key=lambda entry: entry["name"])}

    except (BotoCoreError, ClientError, KeyError, TypeError, ValueError, yaml.YAMLError):
        raise HTTPException(503, "tool catalogue unavailable") from None


@router.get("/catalog")
async def get_catalog(
    tenant_id: str = Query(min_length=1, max_length=255),
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await authorize(db, current_user, tenant_id)
    return await run_in_threadpool(gateway_catalogue)


@router.get("/entitlements")
async def get_entitlements(
    tenant_id: str = Query(min_length=1, max_length=255),
    team_id: str | None = Query(default=None, min_length=1, max_length=255),
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await authorize(db, current_user, tenant_id)
    if team_id is not None:
        await require_team(db, tenant_id, team_id)
    entries = (
        await db.scalars(
            select(ToolEntitlement).where(
                ToolEntitlement.org_id == tenant_id,
                ToolEntitlement.team_id.in_(["", team_id] if team_id else [""]),
            )
        )
    ).all()
    return {
        "tenant_id": tenant_id,
        "team_id": team_id,
        "entitlements": [
            {
                "team_id": entry.team_id or None,
                "tool_name": entry.tool_name,
                "enabled": entry.enabled,
                "max_cost_usd": str(entry.max_cost_usd) if entry.max_cost_usd is not None else None,
                "revision": entry.revision,
            }
            for entry in entries
        ],
    }


async def require_team(db: AsyncSession, tenant_id: str, team_id: str) -> None:
    team = await db.scalar(select(Team.id).where(Team.org_id == tenant_id, Team.id == team_id))
    if team is None:
        raise HTTPException(404, "Team not found in tenant")


@router.put("/entitlements")
async def put_entitlement(
    body: EntitlementWrite,
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await authorize(db, current_user, body.tenant_id)
    if body.team_id is not None:
        await require_team(db, body.tenant_id, body.team_id)
    if body.enabled and body.tool_name not in {tool["name"] for tool in (await run_in_threadpool(gateway_catalogue))["tools"]}:
        raise HTTPException(422, "Tool not found in deployed gateway catalogue")
    try:
        entry = await db.get(ToolEntitlement, (body.tenant_id, body.team_id or "", body.tool_name), with_for_update=True)
        if (entry.revision if entry else 0) != body.expected_revision:
            raise HTTPException(409, "Tool entitlement changed; reload and retry")
        if entry is None:
            entry = ToolEntitlement(org_id=body.tenant_id, team_id=body.team_id or "", tool_name=body.tool_name, revision=1)
            db.add(entry)
        else:
            entry.revision += 1
        entry.enabled = body.enabled
        entry.max_cost_usd = body.max_cost_usd
        await write_admin_audit(
            db,
            actor=current_user,
            action="update_tool_entitlement",
            target_type="tool_entitlement",
            target_id=body.tool_name,
            org_id=body.tenant_id,
        )
        mark_admin_effects()
        await db.flush()
        return {
            "tenant_id": body.tenant_id,
            "team_id": body.team_id,
            "tool_name": body.tool_name,
            "enabled": entry.enabled,
            "max_cost_usd": str(entry.max_cost_usd) if entry.max_cost_usd is not None else None,
            "revision": entry.revision,
        }
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "Tool entitlement changed; reload and retry") from None
    except SQLAlchemyError:
        await db.rollback()
        raise HTTPException(503, "tool entitlement unavailable") from None
