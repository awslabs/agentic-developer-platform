"""Versioned tools decision plane for the independently deployed façade."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.activity.service import ActivityService
from src.agentauth.adapter import CREDENTIAL_HEADER
from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.chat_data_routes import contract_errors
from src.agentauth.chat_tools import authenticate_crew
from src.agentauth.execution import ExecutionStateError
from src.agentauth.routes import get_agent_runtime, require_agent_transport
from src.agentauth.run_credential import CredentialError
from src.agentauth.store import AuthorityStoreError
from src.agentauth.workload import WORKLOAD_HEADER, WorkloadRefusedError
from src.auth.agent_registry import parse_assumed_role_arn
from src.auth.caller_provenance import verified_caller_identity
from src.auth.middleware import validate_cognito_jwt
from src.auth.tenant_context import membership
from src.budget.enforcement_service import BudgetEnforcementService
from src.internal.tool_entitlements import effective_entitlement
from src.internal.tools_catalogue import gateway_catalogue
from src.internal.tools_platform import is_platform_tool
from src.internal.tools_policy import ToolsPolicyStore
from src.ratelimit.routes import get_rate_limit_service
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.identity.oauth_providers import PROVIDER_SCOPES
from src.shared.models.organization import User
from src.shared.models.vault import UserCredential
from src.shared.schemas.auth import TokenContext
from src.shared.schemas.budget import DenyReason

router = APIRouter(dependencies=[Depends(require_agent_transport)])
VENDOR_TOOL_SCOPES = {
    "github___get_user": "read:user",
    "jira___get_issue": "read:jira-work",
    "slack___get_user": "users:read",
    "slack___post_message": "chat:write",
}


class ToolsAuthorizationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    action: Literal["call", "list", "recover", "close"] = "call"
    tool: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}___[a-z][a-z0-9_]{0,63}$")
    arguments: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def require_operation(self):
        if (
            (self.action == "call" and self.tool is None)
            or (self.action == "list" and (self.tool or self.arguments))
            or (self.action in ("recover", "close") and (self.tool is None or self.arguments))
        ):
            raise ValueError("invalid tools operation")
        return self


class ToolDescription(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}___[a-z][a-z0-9_]{0,63}$")
    description: str = Field(min_length=1)
    input_schema: dict = Field(alias="inputSchema")


def require_facade(request: Request) -> None:
    configured_role = os.environ.get("ADP_TOOLS_FACADE_ROLE_ARN", "")
    verified_role = parse_assumed_role_arn(verified_caller_identity(request, settings=get_settings()) or "")
    if not configured_role or verified_role != configured_role:
        raise HTTPException(403, "tools facade identity required")


def same_principal(current, refreshed) -> bool:
    """Compare the authenticated identity, not the context object.

    TokenContext carries per-request private state (budget admission timestamps
    and reservations), so two validations of the same bearer are never ``==``.
    Comparing the model would refuse every human tool call on the re-check.
    """
    fields = ("user_id", "org_id", "team_id", "department_id", "account_type", "auth_source", "cognito_username", "is_admin", "expires_at")
    return all(getattr(current, name, None) == getattr(refreshed, name, None) for name in fields)


async def authenticate_workload(request: Request, runtime):
    try:
        context = await run_in_threadpool(
            runtime.authenticate,
            request.headers.get(CREDENTIAL_HEADER, ""),
            request.headers.get(WORKLOAD_HEADER, ""),
        )
        await runtime.validate_flow(context[2], context[3])
        if context[1].tenant_id != context[3].authority.org_id or not context[3].authority.human_id:
            raise BootstrapRefusedError("human authority does not match run")
        return context
    except (BootstrapRefusedError, CredentialError, ExecutionStateError, WorkloadRefusedError, ValueError, KeyError):
        raise HTTPException(404, "unknown_run") from None
    except (AuthorityStoreError, ClientError, BotoCoreError):
        raise HTTPException(503, "run authority unavailable") from None


async def authenticate_human(request: Request, db: AsyncSession):
    tokens = request.headers.getlist("x-adp-user-authorization")
    if len(tokens) != 1 or request.headers.get(CREDENTIAL_HEADER) or request.headers.get(WORKLOAD_HEADER) or not tokens[0].startswith("Bearer "):
        raise HTTPException(403, "tool authority refused")
    try:
        context = await validate_cognito_jwt(tokens[0])
        if context.account_type != "human" or context.auth_source != "jwt" or not context.org_id:
            raise HTTPException(403, "tool authority refused")
        user, _, team = await membership(db, context, context.org_id)
        if user.user_kind != "human" or user.is_shadow or not (team.id if team else user.team_id):
            raise HTTPException(403, "tool authority refused")
        return context, user, team.id if team else user.team_id
    except HTTPException as exc:
        if exc.status_code >= 500:
            raise HTTPException(503, "tool authority unavailable") from None
        raise HTTPException(403, "tool authority refused") from None


@router.post("/tools/authorize")
@contract_errors
async def tools_authorize(
    body: ToolsAuthorizationBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    runtime=Depends(get_agent_runtime),
):
    require_facade(request)
    bearer = bool(request.headers.getlist("x-adp-user-authorization"))
    crew = bool(request.headers.getlist("x-adp-chat-capability"))
    run_id = workload_id = run_expires_at = task_id = story_id = None
    if crew and bearer:
        raise HTTPException(403, "ambiguous tool identity")
    if bearer:
        context, user, team_id = await authenticate_human(request, db)
        tenant_id, human_id = context.org_id, user.id
    elif crew:
        context = await authenticate_crew(request)
        launch, identity = context
        tenant_id, human_id = launch.tenant_id, launch.user_id
        run_id, workload_id, run_expires_at = identity.run_id, launch.sandbox_uid, launch.expires_at
        user = await db.scalar(select(User).where(User.id == human_id, User.org_id == tenant_id))
        if user is None or user.user_kind != "human" or user.is_shadow or not user.team_id:
            raise HTTPException(403, "tool authority refused")
        team_id = user.team_id
    else:
        context = await authenticate_workload(request, runtime)
        caller, grant = context[1], context[3]
        execution = context[2]
        run_id, workload_id, run_expires_at = caller.invocation_id, context[0].uid, int(grant.expires_at.timestamp())
        task_id = execution.get("task_id", {}).get("S")
        repo = execution.get("repo", {}).get("S")
        issue = execution.get("issue_number", {}).get("N")
        if repo and issue:
            story_id = f"{repo}#{issue}"
        tenant_id, human_id = caller.tenant_id, grant.authority.human_id
        user = await db.scalar(select(User).where(User.id == human_id, User.org_id == tenant_id))
        if user is None or user.user_kind != "human" or user.is_shadow or not user.team_id:
            raise HTTPException(403, "tool authority refused")
        team_id = user.team_id
    if body.action in ("recover", "close"):
        if bearer:
            refreshed, owner, refreshed_team = await authenticate_human(request, db)
            if not same_principal(context, refreshed) or owner.id != human_id or refreshed_team != team_id:
                raise HTTPException(403, "tool authority refused")
        elif (await authenticate_crew(request) if crew else await authenticate_workload(request, runtime)) != context:
            raise HTTPException(404, "unknown_run")
        return {
            "schema_version": "1.0",
            "allowed": True,
            "receipt_id": str(uuid4()),
            "principal": {"user_id": human_id, "root_human_id": human_id, "tenant_id": tenant_id, "team_id": team_id},
            "run_id": run_id,
            "workload_id": workload_id,
            "run_expires_at": run_expires_at,
        }
    policy = await run_in_threadpool(
        ToolsPolicyStore(table_name=runtime.store.table, client=runtime.store.client).get,
        tenant_id=tenant_id,
        owner_id=human_id,
    )
    if not policy or policy.get("status") != "active":
        raise HTTPException(403, "tool authority refused")
    allowed_tools, consented_tools = policy.get("allowed_tools"), policy.get("consented_tools")
    if (
        not isinstance(allowed_tools, list)
        or not isinstance(consented_tools, list)
        or not all(isinstance(name, str) for name in allowed_tools + consented_tools)
    ):
        raise HTTPException(503, "tool policy unavailable")
    catalogue = await run_in_threadpool(gateway_catalogue)
    deployed = {entry["name"] for entry in catalogue["tools"]}
    entitlements = {}

    async def entitlement(permission):
        if permission not in entitlements:
            try:
                entitlements[permission] = await effective_entitlement(db, tenant_id=tenant_id, team_id=team_id, tool_name=permission)
            except SQLAlchemyError:
                raise HTTPException(503, "tool entitlement unavailable") from None
        return entitlements[permission]

    async def eligible(tool):
        permission = tool.replace("___", ".", 1)
        if permission in {"credentials.assume_role", "credentials.materialize"}:
            return None, "private_delivery_unavailable"
        if is_platform_tool(permission):
            # First-party read-only tools execute inside the gateway under the owner's chat
            # identity (/v1/chat/data/tools/call); the façade and AgentCore never run them (#8113).
            return None, "tool_chat_data_plane_only"
        if permission not in deployed:
            return None, "tool_undeployed"
        granted, grant_ceiling = await entitlement(permission)
        if not granted:
            return None, "tool_not_entitled"
        if permission not in allowed_tools:
            return None, "tool_not_allowed"
        if permission not in consented_tools:
            return None, "tool_not_consented"
        try:
            ceiling = Decimal(str(policy.get("tool_max_cost_usd", {}).get(permission)))
        except (AttributeError, InvalidOperation):
            return None, "tool_cost_policy_missing"
        if not ceiling.is_finite() or ceiling <= 0:
            return None, "tool_cost_policy_missing"
        if grant_ceiling is not None:
            ceiling = min(ceiling, grant_ceiling)
        return ceiling, None

    preflight = None
    if body.action == "call":
        preflight = await eligible(body.tool)
        if preflight[1] is not None:
            raise HTTPException(403, preflight[1])

    receipt_id = str(uuid4())
    budget_context = TokenContext(
        user_id=human_id,
        org_id=tenant_id,
        team_id=team_id,
        department_id="",
        account_type="human",
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )

    async def permitted(tool):
        ceiling, denial = preflight if preflight is not None else await eligible(tool)
        if denial is not None:
            return None
        if body.action == "call":
            try:
                rate = await get_rate_limit_service(request).consume_tool_rate_limit(budget_context, tool)
            except (TimeoutError, OSError, RuntimeError):
                raise HTTPException(503, "tool rate limit unavailable") from None
            if not rate.allowed:
                raise HTTPException(
                    429,
                    detail="tool_rate_limit_exceeded",
                    headers={"Retry-After": str(max(1, rate.retry_after_seconds or 1))},
                )
        budget = await BudgetEnforcementService().check_budget_hierarchy(
            budget_context,
            ceiling,
            request_id=receipt_id,
            reserve=body.action == "call",
            tool_estimate=body.action == "call",
        )
        if body.action == "call" and not budget.allowed:
            if budget.deny_reason == DenyReason.BUDGET_EXCEEDED:
                raise HTTPException(429, "tool_budget_exceeded", headers={"Retry-After": "60"})
            raise HTTPException(503, "tool budget unavailable", headers={"Retry-After": "5"})
        return ceiling if budget.allowed else None

    connection_scopes = []
    if (
        body.action == "call"
        and body.tool.split("___", 1)[0] in {"github", "jira", "slack"}
        and body.tool.replace("___", ".", 1) in allowed_tools
        and body.tool.replace("___", ".", 1) in consented_tools
    ):
        required_scope = VENDOR_TOOL_SCOPES.get(body.tool)
        if required_scope is None:
            raise HTTPException(403, "scope_not_granted")
        provider = "atlassian" if body.tool.startswith("jira___") else body.tool.split("___", 1)[0]
        service, expected_scopes = PROVIDER_SCOPES[provider]
        credential = await db.scalar(
            select(UserCredential).where(
                UserCredential.org_id == tenant_id,
                UserCredential.user_id == human_id,
                UserCredential.team_id.is_(None),
                UserCredential.domain_app_id.is_(None),
                UserCredential.service == service,
                UserCredential.provider == "agentcore-identity",
                UserCredential.credential_type == "oauth_token",
            )
        )
        workload_name = get_settings().oauth_workload_name
        if (
            credential is not None
            and credential.org_id == tenant_id
            and credential.user_id == human_id
            and credential.team_id is None
            and credential.domain_app_id is None
            and credential.agent_consent is True
            and workload_name.endswith("-oauth-user")
            and credential.secret_arn == f"agentcore-identity:{workload_name}:{provider}"
            and credential.scopes == {"oauth_scopes": expected_scopes}
            and (credential.expires_at is None or credential.expires_at.replace(tzinfo=UTC) > datetime.now(UTC))
        ):
            connection_scopes = expected_scopes
        if required_scope not in connection_scopes:
            raise HTTPException(403, "scope_not_granted")
    if body.action == "list":
        catalog = policy.get("catalog", [])
        if not isinstance(catalog, list) or len(catalog) > 64:
            raise HTTPException(503, "tool catalog unavailable")
        # Knowledge metadata comes only from the fresh authenticated producer.
        # Replace stale policy snapshots and discover newly exposed operations;
        # eligible()/permitted() still enforce existing grants and consent.
        catalog = [
            entry for entry in catalog if not isinstance(entry, dict) or not str(entry.get("name", "")).startswith(("knowledge___", "credentials___"))
        ]
        catalog.extend(
            {"name": entry["name"].replace(".", "___", 1), "description": entry["description"], "inputSchema": entry["inputSchema"]}
            for entry in catalogue["tools"]
            if entry.get("connector") in {"knowledge", "credentials"}
        )
        try:
            tools = [ToolDescription.model_validate(entry) for entry in catalog]
        except ValidationError:
            raise HTTPException(503, "tool catalog unavailable") from None
        listing = [tool.model_dump(by_alias=True) for tool in tools if await permitted(tool.name)]
    else:
        estimated_cost = await permitted(body.tool)
        if not estimated_cost:
            raise HTTPException(403, "tool authority refused")
    if bearer:
        refreshed, owner, refreshed_team = await authenticate_human(request, db)
        if not same_principal(context, refreshed) or owner.id != human_id or refreshed_team != team_id:
            raise HTTPException(403, "tool authority refused")
    elif (await authenticate_crew(request) if crew else await authenticate_workload(request, runtime)) != context:
        raise HTTPException(404, "unknown_run")
    decision = {
        "schema_version": "1.0",
        "allowed": True,
        "receipt_id": receipt_id,
        "principal": {
            "user_id": human_id,
            "root_human_id": human_id,
            "tenant_id": tenant_id,
            "team_id": team_id,
        },
        "run_id": run_id,
        "workload_id": workload_id,
        "run_expires_at": run_expires_at,
        "connection_scopes": connection_scopes,
    }
    if body.action == "list":
        decision["tools"] = listing
        decision["dynamic_catalogue_unavailable"] = any(
            connector.get("dynamic") and connector.get("discovery_status") != "ready" for connector in catalogue.get("connectors", [])
        )
    else:
        table_name = os.environ.get("WEBHOOK_EVENTS_TABLE")
        if not table_name:
            raise HTTPException(503, "tool activity unavailable")
        try:
            await run_in_threadpool(
                ActivityService(table_name=table_name).record_tool_call,
                receipt_id=receipt_id,
                user_id=human_id,
                tenant_id=tenant_id,
                team_id=team_id,
                tool=body.tool,
                estimated_cost_usd=estimated_cost,
                run_id=run_id,
                task_id=task_id,
                story_id=story_id,
            )
        except (ClientError, BotoCoreError):
            raise HTTPException(503, "tool activity unavailable") from None
    return decision
