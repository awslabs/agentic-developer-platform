"""A Product member selects intent; only the isolated reconciler holds admin access."""

import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from src.auth.dependencies import get_current_user
from src.gitlab.home_models import ProductGitlabAutomation
from src.gitlab.homes import enabled, scoped_product
from src.knowledge.product_access import require_product_access
from src.products.models import Product, ProductProjectBinding, Project
from src.shared.database import get_db
from src.shared.models.base import utcnow

router = APIRouter(prefix="/v1/products", tags=["products"])
DEFAULT_PERSONAS = frozenset(f"agent-codex-{name}" for name in ("developer", "architect", "product", "intent-refinement", "reviewer", "pm"))


def configured():
    return enabled() and bool(os.getenv("ADP_GITLAB_AUTOMATION_TABLE"))


class AutomationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    personas: list[str] = Field(default_factory=lambda: sorted(DEFAULT_PERSONAS), min_length=1, max_length=6)
    expected_revision: int = Field(default=0, ge=0)

    @field_validator("personas")
    @classmethod
    def supported_personas(cls, value):
        if not set(value) <= DEFAULT_PERSONAS or len(value) != len(set(value)):
            raise ValueError("Select supported GitLab personas; Operations needs a separately approved scope")
        return sorted(value)


def view(row):
    if row is None:
        return {"enabled": False, "revision": 0, "status": "not_enabled", "personas": sorted(DEFAULT_PERSONAS), "repositories": []}
    return {
        "enabled": row.enabled,
        "revision": row.revision,
        "status": row.status,
        "personas": row.personas,
        "default_project_id": row.default_project_id,
        "repositories": row.repositories,
        "checked_at": row.checked_at.isoformat() if row.checked_at else None,
        "error_code": row.error_code,
    }


@router.get("/{product_id}/gitlab/automation", operation_id="getProductGitlabAutomation")
async def get_automation(product_id: str, actor=Depends(get_current_user), db=Depends(get_db)):
    product, _ = await scoped_product(db, actor, product_id)
    row = await db.get(ProductGitlabAutomation, (product.tenant_id, product.id))
    return JSONResponse({**view(row), "available": configured()}, headers={"Cache-Control": "no-store"})


@router.put("/{product_id}/gitlab/automation", operation_id="configureProductGitlabAutomation")
async def configure_automation(product_id: str, request: AutomationRequest, actor=Depends(get_current_user), db=Depends(get_db)):
    if actor.account_type != "human":
        raise HTTPException(404, detail={"code": "not_found"})
    access = await require_product_access(db, actor, product_id, write=True)
    # Serialize intent changes with the worker, including initial creation.
    product = await db.scalar(select(Product).where(Product.tenant_id == actor.org_id, Product.id == product_id).with_for_update())
    access = await require_product_access(db, actor, product_id, write=True, lock=True)
    if product.lifecycle_status == "retired":
        raise HTTPException(409, detail={"code": "product_retired"})
    if not configured():
        raise HTTPException(503, detail={"code": "gitlab_automation_not_configured"})
    row = await db.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
    if row is not None and row.enabled == request.enabled and row.personas == request.personas:
        return JSONResponse(view(row), headers={"Cache-Control": "no-store"})
    if request.expected_revision != (row.revision if row else 0):
        raise HTTPException(412, detail={"code": "stale_revision"})
    base = await db.scalar(
        select(ProductProjectBinding.project_id)
        .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
        .where(
            ProductProjectBinding.tenant_id == product.tenant_id,
            ProductProjectBinding.product_id == product.id,
            ProductProjectBinding.valid_to.is_(None),
            ProductProjectBinding.is_base.is_(True),
            Project.archived_at.is_(None),
        )
    )
    if not base:
        raise HTTPException(409, detail={"code": "active_base_project_required"})
    if row is None:
        row = ProductGitlabAutomation(tenant_id=product.tenant_id, product_id=product.id, default_project_id=base, revision=0)
        db.add(row)
    row.enabled, row.personas = request.enabled, request.personas
    row.revision += 1
    row.updated_by, row.updated_at = access.member_id, utcnow()
    row.status, row.error_code = "preparing" if request.enabled else "disabled", None
    await db.commit()
    return JSONResponse(view(row), status_code=202, headers={"Cache-Control": "no-store"})
