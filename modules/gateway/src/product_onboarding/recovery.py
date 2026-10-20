"""Reconcile persisted handoffs by observation, never by repeating effects."""

from datetime import UTC

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.product_onboarding.callback_auth import mint_callback_token, verify_callback_token
from src.product_onboarding.callbacks import Callback, PeerReceipt, apply_callback
from src.product_onboarding.handoffs import handoff_view, observed_handoff_effect
from src.product_onboarding.routes import headers, preconditions
from src.products.models import ProductOnboardingSession, ProductOperation
from src.products.routes import require_profile_admission, scoped_product
from src.shared.database import get_db
from src.shared.identity.product_scope import product_member
from src.shared.models.base import utcnow
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/operations", tags=["products"])


async def scoped_handoff(db: AsyncSession, actor: TokenContext, product_id: str, project_id: str, operation_id: str):
    member, product, _ = await scoped_product(db, actor, product_id, project_id)
    operation = await db.scalar(
        select(ProductOperation).where(ProductOperation.tenant_id == actor.org_id, ProductOperation.id == operation_id).with_for_update()
    )
    if (
        operation is None
        or operation.product_id != product_id
        or operation.project_id != project_id
        or operation.operation != "startHandoff"
        or member.id not in (operation.actor_id, product.owner_user_id)
    ):
        raise HTTPException(404, detail={"code": "not_found"})
    session = await db.get(ProductOnboardingSession, (actor.org_id, operation.session_id))
    if session is None or session.product_id != product_id or session.project_id != project_id:
        raise HTTPException(404, detail={"code": "not_found"})
    initiator = await product_member(db, user_id=operation.actor_id, org_id=actor.org_id)
    if initiator is None:
        raise HTTPException(404, detail={"code": "not_found"})
    requester = actor.model_copy(update={"user_id": initiator.id, "team_id": initiator.team_id or "", "is_admin": False})
    await scoped_product(db, requester, product_id, project_id)
    return product, operation, session, requester


async def release_session(db: AsyncSession, session: ProductOnboardingSession):
    if session.state != "waiting_external":
        return
    await db.flush()
    remaining = await db.scalar(
        select(ProductOperation.id).where(
            ProductOperation.tenant_id == session.tenant_id,
            ProductOperation.session_id == session.id,
            ProductOperation.state.in_(("pending", "running", "waiting_external", "outcome_unknown")),
        )
    )
    if remaining is None:
        session.state = "open"


@router.post("/{operation_id}/reconcile", status_code=202, operation_id="reconcileOperation", dependencies=[Depends(require_profile_admission)])
async def reconcile_operation(
    product_id: str,
    project_id: str,
    operation_id: str,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    expected_revision: int | None = Header(default=None, alias="If-Profile-Revision"),
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    product, operation, session, requester = await scoped_handoff(db, actor, product_id, project_id, operation_id)
    preconditions(idempotency_key, expected_revision)
    if operation.state == "succeeded":
        response.status_code = 200
    elif product.revision != expected_revision:
        raise HTTPException(412, detail={"code": "stale_revision"})
    else:
        observed_id = await observed_handoff_effect(db, requester, operation)
        if observed_id is not None and (operation.state != "cancelled" or operation.provider_operation_id == observed_id):
            if operation.provider_operation_id is not None and operation.provider_operation_id != observed_id:
                raise HTTPException(409, detail={"code": "effect_identity_conflict"})
            deadline = operation.expires_at
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)
            if operation.state not in ("cancelled", "expired", "failed") and deadline > utcnow():
                token = mint_callback_token(operation)
                producer = verify_callback_token(token, operation)
                await apply_callback(
                    operation.id,
                    Callback(
                        sequence=operation.callback_sequence + 1,
                        binding_generation=operation.request["generation"],
                        receipt=PeerReceipt(
                            tenant_id=operation.tenant_id,
                            product_id=operation.product_id,
                            project_id=operation.project_id,
                            profile_revision=operation.expected_revision,
                            provider_operation_id=observed_id,
                            status="succeeded",
                        ),
                    ),
                    db=db,
                    actor=producer,
                )
            else:
                operation.provider_operation_id = observed_id
                operation.state = "succeeded"
                if operation.receipt is None:
                    operation.receipt = {"coverage": "complete", "provider_operation_id": observed_id}
                operation.updated_at = utcnow()
                await release_session(db, session)
                await db.commit()
        elif operation.state == "cancelled":
            response.status_code = 200
    headers(response, product.revision)
    if response.status_code != 200:
        response.headers["Location"] = f"/products/{product_id}/projects/{project_id}/operations/{operation_id}"
        response.headers["Retry-After"] = "2"
    return handoff_view(operation, product.revision)


@router.post("/{operation_id}/cancel", operation_id="cancelOperation", dependencies=[Depends(require_profile_admission)])
async def cancel_operation(
    product_id: str,
    project_id: str,
    operation_id: str,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    expected_revision: int | None = Header(default=None, alias="If-Profile-Revision"),
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    product, operation, session, requester = await scoped_handoff(db, actor, product_id, project_id, operation_id)
    preconditions(idempotency_key, expected_revision)
    if operation.state not in ("succeeded", "cancelled"):
        if product.revision != expected_revision:
            raise HTTPException(412, detail={"code": "stale_revision"})
        observed_id = await observed_handoff_effect(db, requester, operation)
        if observed_id is not None and operation.provider_operation_id in (None, observed_id):
            operation.provider_operation_id = observed_id
        operation.request = {**operation.request, "generation": operation.request["generation"] + 1}
        operation.state = "cancelled"
        operation.updated_at = utcnow()
        await release_session(db, session)
        await db.commit()
    headers(response, product.revision)
    return handoff_view(operation, product.revision)
