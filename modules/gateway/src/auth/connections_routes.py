"""User-bound AgentCore Identity consent, with only metadata retained by ADP."""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import boto3
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.identity.oauth_providers import PROVIDER_SCOPES
from src.shared.models.audit import AuditLog
from src.shared.models.base import new_uuid
from src.shared.models.vault import OAuthConnectionAttempt, UserCredential

from .middleware import get_current_user_context
from .vault_routes import _resolve_user_id_in_context

router = APIRouter(prefix="/auth/connections/oauth", tags=["connections"])


def get_identity_client():
    return boto3.client("bedrock-agentcore", region_name=get_settings().aws_region)


def _identity_config():
    settings = get_settings()
    parsed = urlparse(settings.oauth_return_url)
    if (
        not settings.oauth_workload_name.endswith("-oauth-user")
        or parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("/auth/connections/oauth/return", "/api/auth/connections/oauth/return")
    ):
        raise HTTPException(status_code=503, detail={"error": "oauth_unavailable"})
    return settings.oauth_workload_name, settings.oauth_return_url


async def _human_caller(caller, db):
    if caller.account_type != "human":
        raise HTTPException(status_code=403, detail={"error": "human_required"})
    await _resolve_user_id_in_context(caller, db)
    if not caller.org_id or not caller.user_id:
        raise HTTPException(status_code=403, detail={"error": "human_required"})
    return caller


class CompleteConsent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str
    session_uri: str


@router.post("/{provider}/start")
async def start_connection(
    provider: str,
    caller=Depends(get_current_user_context),
    db: AsyncSession = Depends(get_db),
    identity=Depends(get_identity_client),
):
    caller = await _human_caller(caller, db)
    if provider not in PROVIDER_SCOPES:
        raise HTTPException(status_code=404, detail={"error": "unknown_provider"})
    workload_name, return_url = _identity_config()
    service, scopes = PROVIDER_SCOPES[provider]
    existing = await db.scalar(
        select(UserCredential.id).where(
            UserCredential.org_id == caller.org_id,
            UserCredential.user_id == caller.user_id,
            UserCredential.service == service,
            UserCredential.provider == "agentcore-identity",
        )
    )
    if existing:
        raise HTTPException(status_code=409, detail={"error": "already_connected"})
    state = secrets.token_urlsafe(32)
    provider_name = f"{workload_name.removesuffix('-oauth-user')}-{provider}-user"
    try:
        workload = await run_in_threadpool(identity.get_workload_access_token_for_user_id, workloadName=workload_name, userId=caller.user_id)
        response = await run_in_threadpool(
            identity.get_resource_oauth2_token,
            workloadIdentityToken=workload["workloadAccessToken"],
            resourceCredentialProviderName=provider_name,
            scopes=scopes,
            oauth2Flow="USER_FEDERATION",
            resourceOauth2ReturnUrl=return_url,
            customState=state,
        )
    except Exception:
        raise HTTPException(status_code=502, detail={"error": "identity_unavailable"}) from None
    if not response.get("authorizationUrl") or not response.get("sessionUri"):
        raise HTTPException(status_code=502, detail={"error": "identity_unavailable"})
    db.add(
        OAuthConnectionAttempt(
            state_digest=hashlib.sha256(state.encode()).hexdigest(),
            org_id=caller.org_id,
            user_id=caller.user_id,
            provider=provider,
            session_uri=response["sessionUri"],
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
    )
    await db.commit()
    return {"authorization_url": response["authorizationUrl"], "state": state, "session_uri": response["sessionUri"]}


@router.get("/return")
async def consent_return(request: Request):
    status = "error" if request.query_params.get("error") else "returned"
    return RedirectResponse(url=f"/settings/connections?oauth_consent={status}", status_code=303)


@router.post("/return", status_code=201)
async def complete_connection(
    body: CompleteConsent,
    caller=Depends(get_current_user_context),
    db: AsyncSession = Depends(get_db),
    identity=Depends(get_identity_client),
):
    caller = await _human_caller(caller, db)
    workload_name, _ = _identity_config()
    attempt = await db.scalar(
        select(OAuthConnectionAttempt)
        .where(
            OAuthConnectionAttempt.state_digest == hashlib.sha256(body.state.encode()).hexdigest(),
            OAuthConnectionAttempt.org_id == caller.org_id,
            OAuthConnectionAttempt.user_id == caller.user_id,
        )
        .with_for_update()
    )
    if (
        not attempt
        or attempt.consumed_at
        or attempt.expires_at.replace(tzinfo=UTC) <= datetime.now(UTC)
        or not secrets.compare_digest(attempt.session_uri, body.session_uri)
    ):
        raise HTTPException(status_code=403, detail={"error": "invalid_consent"})
    service, scopes = PROVIDER_SCOPES[attempt.provider]
    existing = await db.scalar(
        select(UserCredential.id).where(
            UserCredential.org_id == caller.org_id,
            UserCredential.user_id == caller.user_id,
            UserCredential.service == service,
            UserCredential.provider == "agentcore-identity",
        )
    )
    if existing:
        raise HTTPException(status_code=409, detail={"error": "already_connected"})
    try:
        await run_in_threadpool(identity.complete_resource_token_auth, userIdentifier={"userId": caller.user_id}, sessionUri=attempt.session_uri)
    except Exception:
        raise HTTPException(status_code=502, detail={"error": "identity_unavailable"}) from None
    attempt.consumed_at = datetime.now(UTC)
    credential = UserCredential(
        id=new_uuid(),
        org_id=caller.org_id,
        user_id=caller.user_id,
        service=service,
        credential_type="oauth_token",
        provider="agentcore-identity",
        label="AgentCore OAuth",
        secret_arn=f"agentcore-identity:{workload_name}:{attempt.provider}",
        scopes={"oauth_scopes": scopes},
        strict=True,
        agent_consent=True,
    )
    db.add(credential)
    db.add(
        AuditLog(
            org_id=caller.org_id,
            actor_id=caller.user_id,
            event_type="oauth_connection_created",
            details={"service": service, "provider": attempt.provider, "user_id": caller.user_id, "connection_id": credential.id},
        )
    )
    await db.commit()
    return {"id": credential.id, "service": service, "provider": "agentcore-identity"}


@router.delete("/{provider}")
async def disconnect_connection(
    provider: str,
    caller=Depends(get_current_user_context),
    db: AsyncSession = Depends(get_db),
):
    caller = await _human_caller(caller, db)
    if provider not in PROVIDER_SCOPES:
        raise HTTPException(status_code=404, detail={"error": "unknown_provider"})
    service, _ = PROVIDER_SCOPES[provider]
    pointer = await db.scalar(
        select(UserCredential)
        .where(
            UserCredential.org_id == caller.org_id,
            UserCredential.user_id == caller.user_id,
            UserCredential.service == service,
            UserCredential.provider == "agentcore-identity",
        )
        .with_for_update()
    )
    cancelled = await db.execute(
        delete(OAuthConnectionAttempt).where(
            OAuthConnectionAttempt.org_id == caller.org_id,
            OAuthConnectionAttempt.user_id == caller.user_id,
            OAuthConnectionAttempt.provider == provider,
        )
    )
    if pointer:
        await db.delete(pointer)
        db.add(
            AuditLog(
                org_id=caller.org_id,
                actor_id=caller.user_id,
                event_type="oauth_connection_disconnected",
                details={
                    "service": service,
                    "provider": provider,
                    "user_id": caller.user_id,
                    "connection_id": pointer.id,
                    "identity_token_revoked": False,
                },
            )
        )
    elif cancelled.rowcount:
        db.add(
            AuditLog(
                org_id=caller.org_id,
                actor_id=caller.user_id,
                event_type="oauth_connection_cancelled",
                details={"service": service, "provider": provider, "user_id": caller.user_id},
            )
        )
    await db.commit()
    return {"status": "disconnected", "identity_token_revoked": False}
