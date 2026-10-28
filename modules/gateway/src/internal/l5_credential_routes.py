"""Issue scoped AWS sessions only after current L5 work and Product delegation checks."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import boto3
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.aws_connection_authority import require_assumed_identity, verified_connection_evidence
from src.auth.vault_service import _visible_credential_filter
from src.internal.assume_role_routes import AssumeRoleRequestBody, assume_bound_role, get_secrets_manager
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.credential_binding import BindingResult
from src.internal.l5_product_routes import service_actor
from src.internal.service_authorization import require_service_operation
from src.products.models import Product
from src.products.routes import scoped_product
from src.shared.database import get_db
from src.shared.identity.product_scope import owner_scope, product_member, service_product_scope
from src.shared.models.base import utcnow
from src.shared.models.vault import CredentialServiceDelegation, UserCredential
from src.shared.services.secrets_manager import SecretsManagerHelper

router = APIRouter(prefix="/internal/v1/l5", tags=["internal-l5"], dependencies=[Depends(verify_internal_or_irsa)])


class ConnectionRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str = Field(min_length=1, max_length=255)
    project_id: str = Field(min_length=1, max_length=255)
    source_connection_id: str = Field(min_length=1, max_length=255)
    record_type: str = Field(min_length=1, max_length=255)
    record_id: str = Field(min_length=1, max_length=255)
    record_revision: str = Field(min_length=1, max_length=512)


class CredentialSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delegation_id: str = Field(min_length=1, max_length=255)
    delegation_revision: int = Field(ge=1)
    operation_id: str = Field(min_length=1, max_length=255)
    attempt_id: str = Field(min_length=1, max_length=255)
    connection_ref: ConnectionRef


@dataclass(frozen=True)
class L5WorkPermit:
    tenant_id: str
    product_id: str
    project_id: str
    source_connection_id: str
    operation_id: str
    attempt_id: str
    lease_fence: int
    binding_generation: int
    expires_at: datetime
    admitted_source_snapshot_ids: frozenset[str] = frozenset()


WorkAuthorizer = Callable[[CredentialServiceDelegation, CredentialSessionRequest], Awaitable[L5WorkPermit]]


async def unavailable_work_authorizer(grant: CredentialServiceDelegation, body: CredentialSessionRequest) -> L5WorkPermit:
    raise HTTPException(503, detail={"code": "work_authority_unavailable"})


def get_l5_work_authorizer() -> WorkAuthorizer:
    return unavailable_work_authorizer


def active_grant(
    grant: CredentialServiceDelegation,
    body: CredentialSessionRequest,
    permit: L5WorkPermit,
    *,
    minimum_remaining: timedelta = timedelta(seconds=900),
) -> datetime:
    expiry = grant.expires_at.replace(tzinfo=UTC) if grant.expires_at.tzinfo is None else grant.expires_at
    work_expiry = permit.expires_at.replace(tzinfo=UTC) if permit.expires_at.tzinfo is None else permit.expires_at
    if (
        grant.revoked_at is not None
        or grant.revision != body.delegation_revision
        or grant.operation_id != body.operation_id
        or grant.attempt_id != body.attempt_id
        or grant.lease_fence != permit.lease_fence
        or grant.binding_generation != permit.binding_generation
        or permit.lease_fence < 1
        or permit.binding_generation < 1
        or (permit.tenant_id, permit.product_id, permit.project_id, permit.source_connection_id, permit.operation_id, permit.attempt_id)
        != (grant.tenant_id, grant.product_id, grant.project_id, grant.credential_id, body.operation_id, body.attempt_id)
    ):
        raise HTTPException(409, detail={"code": "stale_delegation_or_attempt"})
    deadline = min(expiry, work_expiry)
    if deadline <= utcnow() + minimum_remaining:
        raise HTTPException(403, detail={"code": "delegation_expiring"})
    return deadline


async def verify_assumed_session(session, role_arn: str, account_id: str) -> dict:
    if not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", session.region):
        raise HTTPException(403, detail={"code": "selected_role_mismatch"})

    def inspect():
        client = boto3.Session(
            aws_access_key_id=session.access_key_id,
            aws_secret_access_key=session.secret_access_key,
            aws_session_token=session.session_token,
            region_name=session.region,
        ).client("sts")
        return client.get_caller_identity()

    try:
        identity = await asyncio.to_thread(inspect)
    except Exception as exc:
        raise HTTPException(503, detail={"code": "selected_connection_unavailable"}) from exc
    if identity.get("Account") != account_id:
        raise HTTPException(403, detail={"code": "selected_role_mismatch"})
    try:
        require_assumed_identity(SimpleNamespace(assumed_role_arn=identity.get("Arn")), role_arn)
    except (HTTPException, AttributeError, TypeError) as exc:
        raise HTTPException(403, detail={"code": "selected_role_mismatch"}) from exc
    return {
        "account_id": account_id,
        "role_arn": role_arn,
        "region": session.region,
        "verified_at": utcnow().isoformat().replace("+00:00", "Z"),
    }


@router.post("/credential-session", operation_id="getL5CredentialSession")
async def credential_session(
    body: CredentialSessionRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    secrets_manager: SecretsManagerHelper = Depends(get_secrets_manager),
    work_authorizer: WorkAuthorizer = Depends(get_l5_work_authorizer),
):
    actor = service_actor(request)
    require_service_operation(request, "l5:credential-session")
    grant = await db.get(CredentialServiceDelegation, body.delegation_id)
    if grant is None:
        raise HTTPException(403, detail={"code": "delegation_denied"})
    grant = await service_product_scope(db, actor, grant.id, grant.product_id, grant.project_id, "credential:session")
    if grant is None or body.connection_ref.tenant_id != grant.tenant_id or body.connection_ref.project_id != grant.project_id:
        raise HTTPException(403, detail={"code": "delegation_denied"})
    if body.connection_ref.model_dump() not in (grant.sources or []):
        raise HTTPException(403, detail={"code": "delegation_denied"})
    await scoped_product(db, actor, grant.product_id, grant.project_id, grant.id)
    credential = await db.get(UserCredential, grant.credential_id)
    if (
        credential is None
        or credential.org_id != grant.tenant_id
        or credential.service != "aws"
        or credential.credential_type != "aws_role"
        or body.connection_ref.source_connection_id != credential.id
        or body.connection_ref.record_type != "credential"
        or body.connection_ref.record_id != credential.id
        or body.connection_ref.record_revision != credential.aws_verified_version_id
    ):
        raise HTTPException(403, detail={"code": "delegation_denied"})
    member = await product_member(db, user_id=grant.created_by, org_id=grant.tenant_id)
    if member is None or not await db.scalar(select(Product.id).where(Product.id == grant.product_id, owner_scope(member, grant.tenant_id))):
        raise HTTPException(403, detail={"code": "delegation_denied"})
    owner = actor.model_copy(
        update={
            "account_type": "human",
            "user_id": member.id,
            "team_id": member.team_id,
            "org_id": grant.tenant_id,
            "is_admin": False,
        }
    )
    visible = _visible_credential_filter(owner)
    if not visible or not await db.scalar(select(UserCredential.id).where(UserCredential.id == credential.id, or_(*visible))):
        raise HTTPException(403, detail={"code": "delegation_denied"})
    try:
        verified_connection_evidence(credential)
    except HTTPException as exc:
        raise HTTPException(503, detail={"code": "selected_connection_unavailable"}) from exc
    permit = await work_authorizer(grant, body)
    if not isinstance(permit, L5WorkPermit):
        raise HTTPException(503, detail={"code": "work_authority_unavailable"})
    deadline = active_grant(grant, body, permit)
    selected_id = credential.id
    selected_version = credential.aws_verified_version_id
    selected_role = (credential.scopes or {}).get("role_arn")
    selected_account = (credential.scopes or {}).get("account_id")
    if not isinstance(selected_role, str) or not isinstance(selected_account, str):
        raise HTTPException(503, detail={"code": "selected_connection_unavailable"})

    async def validate(selected, *, revalidate=False):
        if selected.id != selected_id or selected.org_id != grant.tenant_id:
            raise HTTPException(403, detail={"code": "delegation_denied"})
        if revalidate:
            await db.refresh(grant)
            await db.refresh(selected)
            latest_permit = await work_authorizer(grant, body)
            if not isinstance(latest_permit, L5WorkPermit) or latest_permit != permit:
                raise HTTPException(409, detail={"code": "stale_delegation_or_attempt"})
            active_grant(grant, body, latest_permit)
            if body.connection_ref.model_dump() not in (grant.sources or []):
                raise HTTPException(403, detail={"code": "delegation_denied"})
            current_member = await product_member(db, user_id=grant.created_by, org_id=grant.tenant_id)
            if current_member is None or not await db.scalar(
                select(Product.id).where(Product.id == grant.product_id, owner_scope(current_member, grant.tenant_id))
            ):
                raise HTTPException(403, detail={"code": "delegation_denied"})
            visible = _visible_credential_filter(owner)
            if not visible or not await db.scalar(select(UserCredential.id).where(UserCredential.id == selected.id, or_(*visible))):
                raise HTTPException(403, detail={"code": "delegation_denied"})
            if selected.aws_verified_version_id != selected_version or (selected.scopes or {}).get("role_arn") != selected_role:
                raise HTTPException(409, detail={"code": "selected_connection_changed"})
        from src.agentauth.broker_identity import verify_selected_user_credential

        await verify_selected_user_credential(request, selected, db=db, revalidate=revalidate)

    bound = BindingResult(
        resolved_user_id=member.id,
        from_registry=True,
        drift_detected=False,
        body_user_id=None,
        tenant_id=grant.tenant_id,
    )
    delivered = await assume_bound_role(
        AssumeRoleRequestBody(user_id=member.id, agent_id=grant.service_id, task_id=body.operation_id, label=credential.label),
        request,
        db,
        secrets_manager,
        binding=bound,
        validate=validate,
        audit_fields={"l5_delegation_id": grant.id, "l5_operation_id": body.operation_id, "l5_attempt_id": body.attempt_id},
    )
    identity = await verify_assumed_session(delivered, selected_role, selected_account)
    expires_at = datetime.fromisoformat(delivered.expiration.replace("Z", "+00:00"))
    if expires_at.tzinfo is None or not utcnow() < expires_at <= deadline:
        raise HTTPException(409, detail={"code": "stale_delegation_or_attempt"})
    await validate(credential, revalidate=True)
    try:
        verified_connection_evidence(credential)
    except HTTPException as exc:
        raise HTTPException(503, detail={"code": "selected_connection_unavailable"}) from exc
    response.headers["Cache-Control"] = "no-store"
    return {
        "access_key_id": delivered.access_key_id,
        "secret_access_key": delivered.secret_access_key,
        "session_token": delivered.session_token,
        "expires_at": expires_at.isoformat().replace("+00:00", "Z"),
        "provider_identity": identity,
        "delegation_revision": grant.revision,
        "operation_id": body.operation_id,
        "attempt_id": body.attempt_id,
    }
