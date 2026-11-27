"""A Product member selects intent; only the isolated reconciler holds admin access."""

import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from src.auth.dependencies import get_current_user
from src.gitlab.automation_config import DEFAULT_PERSONAS, active_base_project
from src.gitlab.home_models import ProductGitlabAutomation
from src.gitlab.homes import enabled, scoped_product
from src.knowledge.product_access import require_product_access
from src.products.models import Product
from src.shared.database import get_db
from src.shared.models.base import utcnow

router = APIRouter(prefix="/v1/products", tags=["products"])


def configured():
    return enabled() and bool(os.getenv("ADP_GITLAB_AUTOMATION_TABLE"))


class AutomationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    personas: list[str] = Field(default_factory=lambda: sorted(DEFAULT_PERSONAS), min_length=1, max_length=7)
    expected_revision: int = Field(default=0, ge=0)

    @field_validator("personas")
    @classmethod
    def supported_personas(cls, value):
        if not set(value) <= DEFAULT_PERSONAS or len(value) != len(set(value)):
            raise ValueError("Select supported GitLab personas; Operations needs a separately approved scope")
        return sorted(value)


class CredentialPreparationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    native_project_id: int = Field(strict=True, gt=0)
    expected_revision: int = Field(default=0, ge=0)


def view(row):
    if row is None:
        return {"enabled": True, "revision": 0, "status": "preparing", "personas": sorted(DEFAULT_PERSONAS), "repositories": []}
    return {
        "enabled": row.enabled,
        "revision": row.revision,
        "status": row.status,
        "personas": row.personas,
        "default_project_id": row.default_project_id,
        "credential_preparation_project_id": row.credential_preparation_project_id,
        "repositories": (
            [{key: item[key] for key in ("project_id", "agent_user_id", "status") if key in item} for item in row.repositories]
            if row.credential_preparation_project_id is not None
            else row.repositories
        ),
        "checked_at": row.checked_at.isoformat() if row.checked_at else None,
        "error_code": row.error_code,
    }


@router.get("/{product_id}/gitlab/automation", operation_id="getProductGitlabAutomation")
async def get_automation(product_id: str, actor=Depends(get_current_user), db=Depends(get_db)):
    product, _ = await scoped_product(db, actor, product_id)
    row = await db.get(ProductGitlabAutomation, (product.tenant_id, product.id))
    return JSONResponse({**view(row), "available": configured()}, headers={"Cache-Control": "no-store"})


@router.post("/{product_id}/gitlab/automation/prepare-credentials", operation_id="prepareProductGitlabCredentials")
async def prepare_credentials(product_id: str, request: CredentialPreparationRequest, actor=Depends(get_current_user), db=Depends(get_db)):
    """Record inert owner intent; credentials stay with the isolated reconciler.

    This intent may precede automation runtime configuration. Requiring that
    runtime first would let its default enrollment install a hook before the
    owner could select credential-only preparation.
    """
    if actor.account_type != "human":
        raise HTTPException(404, detail={"code": "not_found"})
    await require_product_access(db, actor, product_id, write=True)
    product = await db.scalar(select(Product).where(Product.tenant_id == actor.org_id, Product.id == product_id).with_for_update())
    access = await require_product_access(db, actor, product_id, write=True, lock=True)
    if product.archived_at or product.lifecycle_status == "retired":
        raise HTTPException(409, detail={"code": "product_retired"})
    if not enabled():
        raise HTTPException(503, detail={"code": "gitlab_not_configured"})
    row = await db.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
    if row is not None and (
        row.enabled
        or row.credential_preparation_project_id not in (None, request.native_project_id)
        or (row.repositories and row.credential_preparation_project_id is None)
    ):
        raise HTTPException(409, detail={"code": "credential_preparation_conflict"})
    if request.expected_revision != (row.revision if row else 0):
        raise HTTPException(412, detail={"code": "stale_revision"})
    if row is not None and row.credential_preparation_project_id == request.native_project_id and row.status != "credentials_expired":
        return JSONResponse(view(row), headers={"Cache-Control": "no-store"})
    base = await active_base_project(db, product)
    if not base:
        raise HTTPException(409, detail={"code": "active_base_project_required"})
    if row is None:
        row = ProductGitlabAutomation(
            tenant_id=product.tenant_id,
            product_id=product.id,
            default_project_id=base,
            enabled=False,
            personas=sorted(DEFAULT_PERSONAS),
            revision=0,
        )
        db.add(row)
    row.credential_preparation_project_id = request.native_project_id
    # A renewed intent must remain pending even if a provider error changes its
    # display status. The canonical credential store retains the bot identity
    # and any successfully persisted replacement across those retries.
    row.repositories = []
    row.revision += 1
    row.updated_by, row.updated_at = access.member_id, utcnow()
    row.status, row.error_code = "credentials_preparing", None
    await db.commit()
    return JSONResponse(view(row), status_code=202, headers={"Cache-Control": "no-store"})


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
    row = await db.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
    # Owners can cancel the inert intent accepted before automation runtime
    # wiring. Enabling or editing ordinary enrollment still needs that runtime.
    cancelling_preparation = row is not None and row.credential_preparation_project_id is not None and not request.enabled
    if not configured() and not cancelling_preparation:
        raise HTTPException(503, detail={"code": "gitlab_automation_not_configured"})
    if row is not None and row.credential_preparation_project_id is None and row.enabled == request.enabled and row.personas == request.personas:
        return JSONResponse(view(row), headers={"Cache-Control": "no-store"})
    if request.expected_revision != (row.revision if row else 0):
        raise HTTPException(412, detail={"code": "stale_revision"})
    base = await active_base_project(db, product)
    if not base:
        raise HTTPException(409, detail={"code": "active_base_project_required"})
    if row is None:
        row = ProductGitlabAutomation(tenant_id=product.tenant_id, product_id=product.id, default_project_id=base, revision=0)
        db.add(row)
    if row.credential_preparation_project_id is not None:
        # Preparation retains private credential LOCATION metadata for the home
        # worker, never credential values. Do not expose it as normal UI rows.
        row.repositories = []
    row.enabled, row.personas = request.enabled, request.personas
    row.credential_preparation_project_id = None
    row.revision += 1
    row.updated_by, row.updated_at = access.member_id, utcnow()
    row.status, row.error_code = "preparing" if request.enabled else "disabled", None
    await db.commit()
    return JSONResponse(view(row), status_code=202, headers={"Cache-Control": "no-store"})
