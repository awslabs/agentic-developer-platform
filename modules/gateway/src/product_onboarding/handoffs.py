"""Durable requests for an existing administrator or connection workflow."""

from datetime import UTC, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.installations.resolver import InstallationOwnershipError, assert_installation_owned_by
from src.auth.dependencies import get_current_user
from src.auth.vault_service import _visible_credential_filter
from src.product_onboarding.callback_auth import PRODUCER
from src.product_onboarding.routes import fingerprint, headers, preconditions, scoped_session
from src.products.models import ProductOperation
from src.products.routes import require_profile_admission
from src.shared.database import get_db
from src.shared.models.base import new_uuid, utcnow
from src.shared.models.organization import TeamMembership
from src.shared.models.vault import ChannelTenantMap, UserCredential
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}", tags=["products"])


class HandoffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Literal["administrator", "github_connection", "aws_connection", "oauth_connection"]
    action: Literal["assign_team", "connect"]
    binding_id: str | None = Field(default=None, min_length=1, max_length=36)
    provider: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_target(self):
        if self.target == "administrator":
            if self.action != "assign_team" or self.binding_id is not None or self.provider is not None:
                raise ValueError("Administrator handoffs assign a team without a source binding")
        elif self.action != "connect" or self.binding_id is not None:
            raise ValueError("Connection handoffs connect before a source binding exists")
        elif self.target == "oauth_connection" and self.provider is None:
            raise ValueError("OAuth connection handoffs require a provider")
        elif self.target != "oauth_connection" and self.provider is not None:
            raise ValueError("Only OAuth handoffs select a provider")
        return self


def handoff_view(operation: ProductOperation, revision: int) -> dict:
    return {
        "id": operation.id,
        "tenant_id": operation.tenant_id,
        "product_id": operation.product_id,
        "project_id": operation.project_id,
        "revision": revision,
        "state": operation.state,
        "kind": operation.operation,
        "next_action": "Complete the request using the existing administrator or connection workflow.",
        "resume_path": f"/products/{operation.product_id}/projects/{operation.project_id}/onboarding-sessions/{operation.session_id}",
    }


@router.post(
    "/onboarding-sessions/{session_id}/handoffs",
    status_code=202,
    operation_id="startHandoff",
    dependencies=[Depends(require_profile_admission)],
)
async def start_handoff(
    product_id: str,
    project_id: str,
    session_id: str,
    request: HandoffRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    expected_revision: int | None = Header(default=None, alias="If-Profile-Revision"),
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    member, product, _, session = await scoped_session(db, actor, product_id, project_id, session_id)
    if member.id != session.actor_user_id or session.state not in ("open", "waiting_external"):
        raise HTTPException(403, detail={"code": "permission_denied"})
    if product.archived_at is not None:
        raise HTTPException(409, detail={"code": "product_archived"})
    preconditions(idempotency_key, expected_revision)
    body = {"product_id": product_id, "project_id": project_id, "session_id": session_id, "request": request.model_dump()}
    key_hash, digest = fingerprint({"key": idempotency_key}), fingerprint(body)
    existing = await db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == actor.org_id,
            ProductOperation.actor_id == member.id,
            ProductOperation.operation == "startHandoff",
            ProductOperation.key_hash == key_hash,
        )
    )
    if existing is not None:
        if existing.request_hash != digest:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        if existing.expires_at.replace(tzinfo=UTC) <= utcnow():
            raise HTTPException(410, detail={"code": "operation_expired"})
        response.status_code = 200
        headers(response, product.revision)
        return handoff_view(existing, product.revision)
    if product.revision != expected_revision:
        raise HTTPException(412, detail={"code": "stale_revision"})
    if request.target == "administrator":
        if product.team_id is None:
            raise HTTPException(409, detail={"code": "team_not_selected"})
        if (
            await db.scalar(
                select(TeamMembership.id).where(
                    TeamMembership.org_id == actor.org_id,
                    TeamMembership.user_id == member.id,
                    TeamMembership.team_id == product.team_id,
                )
            )
            is not None
        ):
            raise HTTPException(409, detail={"code": "already_assigned"})
    operation_id = new_uuid()
    operation = ProductOperation(
        tenant_id=actor.org_id,
        id=operation_id,
        product_id=product_id,
        project_id=project_id,
        session_id=session_id,
        actor_id=member.id,
        operation="startHandoff",
        expected_revision=expected_revision,
        key_hash=key_hash,
        request_hash=digest,
        state="waiting_external",
        request={
            **body,
            "step_id": "information" if request.target == "administrator" else "basic",
            "generation": 1,
            "sequence": 0,
            "callback_scope": f"product-callback/{operation_id}",
            "callback_producer": PRODUCER,
            **({"team_id": product.team_id, "member_id": member.id} if request.target == "administrator" else {}),
        },
        expires_at=utcnow() + timedelta(days=1),
    )
    db.add(operation)
    session.state = "waiting_external"
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, detail={"code": "idempotency_conflict"}) from None
    headers(response, product.revision)
    response.headers["Location"] = f"/products/{product_id}/projects/{project_id}/operations/{operation.id}"
    response.headers["Retry-After"] = "2"
    return handoff_view(operation, product.revision)


async def observed_handoff_effect(
    db: AsyncSession,
    actor: TokenContext,
    operation: ProductOperation,
    *,
    provider_operation_id: str | None = None,
) -> str | None:
    effect_id = operation.provider_operation_id or provider_operation_id
    target = operation.request.get("request", {}).get("target")
    if target == "administrator":
        effect = await db.scalar(
            select(TeamMembership.id).where(
                TeamMembership.org_id == actor.org_id,
                TeamMembership.user_id == operation.request["member_id"],
                TeamMembership.team_id == operation.request["team_id"],
                TeamMembership.source == "admin",
                TeamMembership.id == effect_id if effect_id is not None else True,
            )
        )
    elif target == "github_connection":
        mapping = await db.scalar(
            select(ChannelTenantMap).where(
                ChannelTenantMap.org_id == actor.org_id,
                ChannelTenantMap.provider == "github",
                ChannelTenantMap.created_at >= operation.created_at,
                ChannelTenantMap.installation_id.is_not(None),
                ChannelTenantMap.ownership_disputed.is_(False),
                ChannelTenantMap.id == effect_id if effect_id is not None else True,
                or_(
                    ~ChannelTenantMap.provider_scope_id.startswith("personal:"),
                    ChannelTenantMap.installed_by_user_id == actor.user_id,
                ),
            )
        )
        effect = None
        if mapping is not None:
            try:
                await assert_installation_owned_by(actor.org_id, int(mapping.installation_id), db=db)
            except (InstallationOwnershipError, ValueError):
                pass
            else:
                effect = mapping.id
    else:
        visible = _visible_credential_filter(actor)
        credential = None
        if visible:
            criteria = [
                UserCredential.org_id == actor.org_id,
                UserCredential.created_at >= operation.created_at,
                UserCredential.service == ("aws" if target == "aws_connection" else operation.request["request"].get("provider")),
                or_(UserCredential.expires_at.is_(None), UserCredential.expires_at > utcnow()),
                or_(*visible),
            ]
            if effect_id is not None:
                criteria.append(UserCredential.id == effect_id)
            if target == "aws_connection":
                criteria.append(UserCredential.aws_verified_at.is_not(None))
            credential = await db.scalar(select(UserCredential).where(*criteria))
        effect = credential.id if credential is not None else None
    return effect


async def handoff_readback(db: AsyncSession, actor: TokenContext, operation: ProductOperation, revision: int) -> dict:
    view = handoff_view(operation, revision)
    if await observed_handoff_effect(db, actor, operation) is not None:
        view["coverage"] = "complete"
        view["next_action"] = "Connection or administrator change observed; awaiting scoped completion callback."
    return view
