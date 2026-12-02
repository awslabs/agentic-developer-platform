"""Fixed-path Knowledge Door bridge; shared keys stay in the gateway (#5195)."""

from __future__ import annotations

import asyncio
import re
from contextlib import aclosing, asynccontextmanager
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from src.agentauth.grants import AUTHORITY_SERVICE_POLICY
from src.agentauth.product_knowledge import (
    authorize_product,
    authorize_product_impact,
    authorize_product_structure,
    product_from_body,
    product_impact_binding_from_body,
    product_structure_asset_from_body,
)
from src.agentauth.routes import AgentRuntime, get_agent_runtime, require_agent_transport
from src.agentauth.run_services import live_context
from src.shared.database import get_session_factory
from src.shared.identity.resolver import resolve_asset_owner_id
from src.shared.identity.workspaces import login_subject_for_user
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import User
from src.shared.models.vault import UserIdentity

MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
SERVICE_TIMEOUT_SECONDS = 30


class DoorNotSentError(httpx.ConnectError):
    """Transport proved the request never left the Gateway."""


_PATHS = {("POST", "call"): "/call", ("POST", "mcp/"): "/mcp/", ("GET", "tools"): "/tools"}
router = APIRouter(prefix="/internal/v1/agent/self", tags=["agent-authority"], dependencies=[Depends(require_agent_transport)])


@asynccontextmanager
async def locked_door_identity(
    record, grant, *, product_id: str | None = None, structure_asset: str | None = None, impact_binding: str | None = None
):
    """Read current tenant membership and linked identity, locking through use.

    These shared locks prevent membership removal or identity reassignment while
    the authenticated request is forwarded. Worker headers/env are never inputs.
    A service root has no human identity and cannot impersonate one at the Door.
    """
    if (
        grant.authority.kind == AUTHORITY_SERVICE_POLICY
        or grant.authority.org_id != record.tenant_id
        or grant.tenant_id != record.tenant_id
        or grant.principal != record.principal
    ):
        raise HTTPException(404, "not found")
    async with get_session_factory()() as db, db.begin():
        user = (
            await db.execute(
                select(User)
                .join(TenantMembership, TenantMembership.user_id == User.id)
                .where(
                    User.id == grant.authority.human_id,
                    User.org_id == record.tenant_id,
                    User.user_kind == "human",
                    User.is_shadow.is_(False),
                    TenantMembership.tenant_id == record.tenant_id,
                    TenantMembership.is_active.is_(True),
                    TenantMembership.revoked_at.is_(None),
                )
                .with_for_update(read=True, of=(User, TenantMembership))
            )
        ).scalar_one_or_none()
        if user is None:
            raise HTTPException(404, "not found")
        linked = (
            await db.execute(
                select(UserIdentity.provider_username)
                .where(UserIdentity.user_id == grant.authority.human_id, UserIdentity.org_id == record.tenant_id, UserIdentity.provider == "github")
                .order_by(UserIdentity.is_primary.desc(), UserIdentity.provider_user_id.asc())
                .limit(1)
                .with_for_update(read=True)
            )
        ).one_or_none()
        headers = {
            "x-tenant-id": record.tenant_id,
            # Forces tenant scoping even when the legacy Door flag is disabled.
            "x-adp-run-service": "true",
        }
        if linked is not None:
            if not isinstance(linked.provider_username, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", linked.provider_username):
                raise HTTPException(404, "not found")
            headers["x-github-login"] = linked.provider_username.lower()
        try:
            subject = await login_subject_for_user(db, user, lock=True)
        except ValueError:
            raise HTTPException(404, "not found") from None
        if not isinstance(subject, str) or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", subject):
            raise HTTPException(404, "not found")
        headers["x-owner-sub"] = subject.lower()
        headers["x-asset-owner-id"] = await resolve_asset_owner_id(db, subject)
        if product_id:
            await authorize_product(db, user_id=user.id, tenant_id=record.tenant_id, product_id=product_id)
            headers["x-product-id"] = product_id
        if structure_asset:
            from src.shared.database_agent_context import get_agent_context_db

            async with aclosing(get_agent_context_db()) as sessions:
                context_db = await anext(sessions)
                await authorize_product_structure(context_db, db, tenant_id=record.tenant_id, product_id=product_id, asset_id=structure_asset)
        if impact_binding:
            from src.shared.database_agent_context import get_agent_context_db

            async with aclosing(get_agent_context_db()) as sessions:
                context_db = await anext(sessions)
                await authorize_product_impact(context_db, db, tenant_id=record.tenant_id, product_id=product_id, source_binding_id=impact_binding)
        # Platform teams are not GitHub teams. Do not fabricate GitHub ACL grants.
        yield headers
        if product_id:
            await authorize_product(db, user_id=grant.authority.human_id, tenant_id=record.tenant_id, product_id=product_id)
        if structure_asset:
            from src.shared.database_agent_context import get_agent_context_db

            async with aclosing(get_agent_context_db()) as sessions:
                context_db = await anext(sessions)
                await authorize_product_structure(context_db, db, tenant_id=record.tenant_id, product_id=product_id, asset_id=structure_asset)
        if impact_binding:
            from src.shared.database_agent_context import get_agent_context_db

            async with aclosing(get_agent_context_db()) as sessions:
                context_db = await anext(sessions)
                await authorize_product_impact(context_db, db, tenant_id=record.tenant_id, product_id=product_id, source_binding_id=impact_binding)


async def bounded_body(request: Request) -> bytes:
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_REQUEST_BYTES:
            raise HTTPException(413, "knowledge request too large")
        chunks.append(chunk)
    return b"".join(chunks)


def door_config(runtime: AgentRuntime | None = None) -> str:
    import os

    env = os.environ if runtime is None or runtime.env is None else runtime.env
    base = env.get("ADP_DOOR_SERVICE_URL", "").rstrip("/")
    parsed = urlsplit(base)
    if (
        not base
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path
    ):
        raise HTTPException(503, "knowledge service unavailable")
    return base


async def forward_door(method: str, url: str, headers: dict[str, str], body: bytes) -> Response:
    # No worker-selected host, path, auth, proxy, cookie, session id or redirects.
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(SERVICE_TIMEOUT_SECONDS, connect=5, pool=5), follow_redirects=False, trust_env=False
        ) as client:
            async with client.stream(method, url, headers=headers, content=body) as upstream:
                if not 200 <= upstream.status_code < 300:
                    raise HTTPException(502, "knowledge service request failed")
                chunks = []
                size = 0
                async for chunk in upstream.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise HTTPException(502, "knowledge response too large")
                    chunks.append(chunk)
                content_type = upstream.headers.get("content-type", "").split(";", 1)[0]
                if content_type not in {"application/json", "text/event-stream"} and upstream.status_code != 202:
                    raise HTTPException(502, "knowledge response invalid")
                return Response(
                    b"".join(chunks),
                    status_code=upstream.status_code,
                    media_type=content_type or None,
                    headers={"Cache-Control": "no-store"},
                )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
        # No redirects or transport retries are enabled. These failures happen
        # before HTTP request bytes can be sent; read/write timeouts do not.
        raise DoorNotSentError("Door connection failed before dispatch") from error


@router.api_route("/knowledge/{path:path}", methods=["GET", "POST"])
async def own_knowledge(path: str, request: Request, runtime: AgentRuntime = Depends(get_agent_runtime)) -> Response:
    target_path = _PATHS.get((request.method, path))
    if target_path is None or request.url.query:
        raise HTTPException(404, "not found")
    initial = await live_context(request, runtime)
    base = door_config(runtime)
    try:
        async with asyncio.timeout(SERVICE_TIMEOUT_SECONDS):
            body = await bounded_body(request)
            product_id = product_from_body(body, target_path)
            product_options = {"product_id": product_id} if product_id else {}
            structure_asset = product_structure_asset_from_body(body, target_path)
            if structure_asset:
                product_options["structure_asset"] = structure_asset
            impact_binding = product_impact_binding_from_body(body, target_path)
            if impact_binding:
                product_options["impact_binding"] = impact_binding
            async with locked_door_identity(initial[2], initial[3], **product_options) as identity:
                current = await live_context(request, runtime)
                if initial[1:] != current[1:]:
                    raise HTTPException(404, "not found")
                from src.agentauth.door_identity import sign_door_identity
                from src.agentauth.envelope import EnvelopeError

                try:
                    assertion = sign_door_identity(
                        principal=current[3].principal,
                        tenant_id=current[2].tenant_id,
                        identity=identity,
                        method=request.method,
                        path=target_path,
                        body=body,
                        env=runtime.env,
                    )
                except EnvelopeError:
                    raise HTTPException(503, "knowledge identity unavailable") from None
                headers = {
                    "x-adp-door-identity": assertion,
                    "content-type": "application/json",
                    "accept": "application/json, text/event-stream",
                }
                response = await forward_door(request.method, base + target_path, headers, body)
                # Do not release private data to a revoked/expired run after a slow query.
                final = await live_context(request, runtime)
                if current[1:] != final[1:]:
                    raise HTTPException(404, "not found")
                return response
    except (httpx.HTTPError, TimeoutError, SQLAlchemyError):
        raise HTTPException(503, "knowledge service unavailable") from None
