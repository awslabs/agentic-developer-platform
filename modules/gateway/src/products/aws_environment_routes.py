"""Read the Product's AWS environments and why each one is or is not usable (#10058).

Phase 0 of `docs/design/product-aws-credentials-for-desktop-agents.md`. A read, nothing
more: no credential is issued here and no authority is created. It is the surface a Dev Box
owner, a desktop agent and the web UI can all ask "which AWS accounts does this Product
have, and can I use them", and get the same answer with a reason attached.

Product visibility is gated by the same two shared primitives every other product-scoped
read uses, `product_member` and `product_visibility_scope`, rather than by a copy of the
rule: a divergence here would be a visibility bug.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.products.aws_environments import product_aws_environments
from src.products.models import Product
from src.shared.database import get_db
from src.shared.identity.product_scope import product_member, product_visibility_scope
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/v1/products", tags=["products"])


@router.get("/{product_id}/aws-environments", operation_id="listProductAwsEnvironments")
async def list_product_aws_environments(
    product_id: str,
    actor: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    member = await product_member(db, user_id=actor.user_id, org_id=actor.org_id, username=actor.cognito_username, account_type=actor.account_type)
    product = await db.scalar(select(Product).where(Product.id == product_id, product_visibility_scope(member, actor.org_id)))
    if product is None:
        raise HTTPException(404, detail={"code": "not_found"})
    # A service principal has no team membership to evaluate, so the member-level reasons
    # do not apply to it; passing None asks for the environment's own state only.
    user_id = None if actor.account_type == "service" else actor.user_id
    view = await product_aws_environments(db, product, user_id=user_id)
    return JSONResponse(view, headers={"Cache-Control": "no-store"})
