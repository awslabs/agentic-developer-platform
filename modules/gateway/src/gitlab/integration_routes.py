"""Product intent for dedicated native-service credentials, never token export."""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from src.auth.dependencies import get_current_user
from src.gitlab.home_models import ProductGitlabIntegrationCredential
from src.gitlab.homes import enabled, scoped_product
from src.gitlab.integration_credentials import PURPOSE, view
from src.knowledge.product_access import require_product_access
from src.products.models import Product
from src.shared.database import get_db
from src.shared.models.base import utcnow

router = APIRouter(prefix="/v1/products", tags=["products"])


class IntegrationCredentialIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    native_project_id: int = Field(gt=0)
    enabled: bool = True
    expected_revision: int = Field(default=0, ge=0)


@router.get("/{product_id}/gitlab/devops-code-review", operation_id="getProductDevopsGitlabCredentials")
async def credentials(product_id: str, actor=Depends(get_current_user), db=Depends(get_db)):
    product, _ = await scoped_product(db, actor, product_id)
    rows = (
        await db.scalars(
            select(ProductGitlabIntegrationCredential).where(
                ProductGitlabIntegrationCredential.tenant_id == product.tenant_id,
                ProductGitlabIntegrationCredential.product_id == product.id,
            )
        )
    ).all()
    return JSONResponse({"available": enabled(), "repositories": [view(row) for row in rows]}, headers={"Cache-Control": "no-store"})


@router.put("/{product_id}/gitlab/devops-code-review", operation_id="prepareProductDevopsGitlabCredential")
async def prepare(product_id: str, body: IntegrationCredentialIntent, actor=Depends(get_current_user), db=Depends(get_db)):
    if actor.account_type != "human":
        raise HTTPException(404, detail={"code": "not_found"})
    await require_product_access(db, actor, product_id, write=True)
    product = await db.scalar(select(Product).where(Product.tenant_id == actor.org_id, Product.id == product_id).with_for_update())
    access = await require_product_access(db, actor, product_id, write=True, lock=True)
    if product.archived_at or product.lifecycle_status == "retired":
        raise HTTPException(409, detail={"code": "product_retired"})
    if not enabled():
        raise HTTPException(503, detail={"code": "gitlab_not_configured"})
    row = await db.get(ProductGitlabIntegrationCredential, (product.tenant_id, product.id, body.native_project_id, PURPOSE), populate_existing=True)
    if body.expected_revision != (row.revision if row else 0):
        raise HTTPException(412, detail={"code": "stale_revision"})
    if row is not None:
        if row.enabled == body.enabled:
            return JSONResponse(view(row), headers={"Cache-Control": "no-store"})
        if body.enabled:
            # Retired/expired provider credentials need explicit renewal and
            # native registration reconciliation, not an implicit new token.
            raise HTTPException(409, detail={"code": "integration_renewal_required"})
    else:
        if not body.enabled:
            raise HTTPException(404, detail={"code": "not_found"})
        row = ProductGitlabIntegrationCredential(
            tenant_id=product.tenant_id,
            product_id=product.id,
            native_project_id=body.native_project_id,
            purpose=PURPOSE,
            revision=0,
        )
        db.add(row)
    row.enabled, row.revision = body.enabled, row.revision + 1
    row.status, row.error_code = "preparing" if body.enabled else "disabling", None
    row.updated_by, row.updated_at = access.member_id, utcnow()
    await db.commit()
    return JSONResponse(view(row), status_code=202, headers={"Cache-Control": "no-store"})
