"""Shared AWS connection management and temporary human sessions."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.aws_connect_routes import _import_response, _resolve_user_id
from src.auth.aws_connection_authority import invalidate_connection, owned_aws_connection
from src.auth.middleware import get_current_user_context
from src.auth.product_aws_authority import connection_for_product, current_project, require_product_member
from src.auth.vault_routes import get_secrets_manager
from src.auth.vault_schemas import CredentialResponse
from src.internal.assume_role_routes import AssumeRoleRequestBody, AssumeRoleResponse, assume_bound_role
from src.internal.credential_binding import BindingResult
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.vault import UserCredential

router = APIRouter(prefix="/auth/credentials/aws/product", tags=["product-aws"])


async def identity(actor, db):
    if actor.account_type != "human":
        raise HTTPException(403, "Human authentication required")
    return await _resolve_user_id(actor.user_id, db, org_id=actor.org_id, username=actor.cognito_username)


class ProductAwsConnectionResponse(CredentialResponse):
    can_manage: bool


@router.get("/{product_id}/connections", response_model=list[ProductAwsConnectionResponse])
async def connections(product_id: str, actor=Depends(get_current_user_context), db: AsyncSession = Depends(get_db)):
    user_id = await identity(actor, db)
    _, product = await require_product_member(db, user_id=user_id, org_id=actor.org_id, product_id=product_id)
    rows = (
        await db.scalars(
            select(UserCredential)
            .where(
                UserCredential.org_id == actor.org_id,
                UserCredential.product_id == product_id,
                UserCredential.service == "aws",
                UserCredential.expires_at.is_(None),
            )
            .order_by(UserCredential.label)
        )
    ).all()
    return [
        ProductAwsConnectionResponse(**CredentialResponse.from_model(row).model_dump(), can_manage=product.owner_user_id == user_id) for row in rows
    ]


class SessionRequest(BaseModel):
    project_id: str | None = None


@router.post("/{product_id}/connections/{credential_id}/session", response_model=AssumeRoleResponse)
async def session(
    product_id: str,
    credential_id: str,
    body: SessionRequest,
    request: Request,
    response: Response,
    actor=Depends(get_current_user_context),
    db: AsyncSession = Depends(get_db),
    sm=Depends(get_secrets_manager),
):
    response.headers["Cache-Control"] = "no-store"
    user_id = await identity(actor, db)
    credential = await connection_for_product(db, credential_id=credential_id, product_id=product_id, org_id=actor.org_id, user_id=user_id)
    project_id = await current_project(db, org_id=actor.org_id, product_id=product_id, project_id=body.project_id)

    async def validate(selected, **kwargs):
        await connection_for_product(db, credential_id=selected.id, product_id=product_id, org_id=actor.org_id, user_id=user_id)
        await current_project(db, org_id=actor.org_id, product_id=product_id, project_id=project_id)

    return await assume_bound_role(
        AssumeRoleRequestBody(user_id=user_id, agent_id="product-member", task_id=project_id, label=credential.label),
        request,
        db,
        sm,
        binding=BindingResult(user_id, True, False, None, tenant_id=actor.org_id),
        validate=validate,
        selected_credential=credential,
        product_context={"tenant_id": actor.org_id, "product_id": product_id, "project_id": project_id},
    )


class AgentAccess(BaseModel):
    enabled: bool


@router.get("/{product_id}/connections/{credential_id}/trust")
async def trust_setup(
    product_id: str, credential_id: str, response: Response, actor=Depends(get_current_user_context), db: AsyncSession = Depends(get_db)
):
    response.headers["Cache-Control"] = "no-store"
    user_id = await identity(actor, db)
    credential = await connection_for_product(
        db, credential_id=credential_id, product_id=product_id, org_id=actor.org_id, user_id=user_id, manage=True
    )
    return _import_response(credential, reused=True)


@router.put("/{product_id}/connections/{credential_id}/agent-access", response_model=CredentialResponse)
async def agent_access(
    product_id: str, credential_id: str, body: AgentAccess, actor=Depends(get_current_user_context), db: AsyncSession = Depends(get_db)
):
    user_id = await identity(actor, db)
    credential = await connection_for_product(
        db, credential_id=credential_id, product_id=product_id, org_id=actor.org_id, user_id=user_id, manage=True, lock=True
    )
    credential.agent_consent = body.enabled
    db.add(
        AuditLog(
            org_id=actor.org_id,
            actor_id=user_id,
            event_type="product_aws_agent_access_changed",
            details={"product_id": product_id, "credential_id": credential.id, "enabled": body.enabled},
        )
    )
    await db.commit()
    return CredentialResponse.from_model(credential)


@router.post("/{product_id}/connections/{credential_id}/disconnect", status_code=204)
async def disconnect(product_id: str, credential_id: str, actor=Depends(get_current_user_context), db: AsyncSession = Depends(get_db)):
    user_id = await identity(actor, db)
    credential = await connection_for_product(
        db, credential_id=credential_id, product_id=product_id, org_id=actor.org_id, user_id=user_id, manage=True, lock=True
    )
    credential.expires_at = datetime.now(UTC)
    credential.agent_consent = False
    invalidate_connection(credential)
    db.add(
        AuditLog(
            org_id=actor.org_id,
            actor_id=user_id,
            event_type="product_aws_disconnected",
            details={"product_id": product_id, "credential_id": credential.id},
        )
    )
    await db.commit()


@router.post("/{product_id}/connections/{credential_id}/share")
async def share_personal(
    product_id: str, credential_id: str, response: Response, actor=Depends(get_current_user_context), db: AsyncSession = Depends(get_db)
):
    """Explicit conversion disables old verification until AWS trust is updated."""
    response.headers["Cache-Control"] = "no-store"
    user_id = await identity(actor, db)
    await require_product_member(db, user_id=user_id, org_id=actor.org_id, product_id=product_id, manage=True)
    # A retried conversion returns its same setup; it never rotates trust.
    existing = await db.scalar(
        select(UserCredential).where(
            UserCredential.id == credential_id,
            UserCredential.org_id == actor.org_id,
            UserCredential.product_id == product_id,
            UserCredential.service == "aws",
            UserCredential.credential_type == "aws_role",
        )
    )
    if existing is not None:
        return _import_response(existing, reused=True)
    credential = await owned_aws_connection(db, credential_id, user_id, actor.org_id, lock=True)
    if (credential.scopes or {}).get("permission_tier") == "deploy-bootstrap":
        raise HTTPException(409, "Deployment bootstrap connections must stay in their authorized deployment workflow")
    if not credential.aws_external_id:
        raise HTTPException(409, "Register this legacy AWS role again before sharing it")
    duplicate = await db.scalar(
        select(UserCredential.id).where(
            UserCredential.org_id == actor.org_id,
            UserCredential.product_id == product_id,
            UserCredential.service == "aws",
            UserCredential.label == credential.label,
            UserCredential.expires_at.is_(None),
        )
    )
    if duplicate:
        raise HTTPException(409, "This product already has an AWS connection with that name")
    credential.user_id = None
    credential.product_id = product_id
    credential.scopes = {**(credential.scopes or {}), "source": "imported_role"}
    invalidate_connection(credential)
    db.add(
        AuditLog(
            org_id=actor.org_id,
            actor_id=user_id,
            event_type="aws_connection_shared_with_product",
            details={"credential_id": credential_id, "product_id": product_id},
        )
    )
    await db.commit()
    return _import_response(credential, reused=True)
