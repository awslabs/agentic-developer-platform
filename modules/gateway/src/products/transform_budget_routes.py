"""The sole authoring surface for the tenant's AWS Transform native allowance."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.access_control import AccessControl
from src.admin.config import AdminRole, Permission
from src.auth.dependencies import get_current_user
from src.budget.transform_budget import (
    ENTITY_ID,
    ENTITY_TYPE,
    aware,
    configuration,
    exposure,
    lock_transform_budget,
    policy_reference,
    revision,
)
from src.products.budget_routes import accessible_project
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.budget import BudgetConfig
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/services/transform/budget", tags=["products"])
CalendarPeriod = Literal["daily", "weekly", "monthly"]


class TransformBudgetWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    budget_amount_usd: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    reason: str = Field(min_length=1, max_length=500)


async def authorize(db, actor, product_id, project_id, *, write=False):
    if actor.account_type != "human" or not actor.org_id:
        raise HTTPException(403, detail={"code": "transform_budget_forbidden"})
    access = AccessControl(db)
    await access.check_permission(actor, Permission.BUDGET_UPDATE if write else Permission.BUDGET_READ, target_org_id=actor.org_id)
    role, _, _ = await access.get_user_role(actor)
    if role not in {AdminRole.PLATFORM_ADMIN, AdminRole.ORG_ADMIN}:
        raise HTTPException(403, detail={"code": "transform_budget_forbidden"})
    product, _, _, _ = await accessible_project(db, actor, project_id)
    if product.id != product_id:
        raise HTTPException(404, detail={"code": "not_found"})


def view(budget, status, tenant_id, product_id, project_id, period):
    amount = budget.budget_amount_usd if budget else None
    return {
        "tenant_id": tenant_id,
        "product_id": product_id,
        "project_id": project_id,
        "entity_type": ENTITY_TYPE,
        "entity_id": ENTITY_ID,
        "scope": "all_transform_admissions_in_tenant",
        "period_type": period,
        "budget_amount_usd": amount,
        "enforcement_mode": "hard",
        "remaining_allowance_usd": max(Decimal(0), amount - status["exposure_usd"]) if amount is not None else None,
        "budget_exceeded": amount is not None and status["exposure_usd"] > amount,
        "policy_ref": policy_reference(budget, project_id) if budget else None,
        "accounting_basis": "admitted_upper_allowances_and_active_or_unknown_carryover",
        **status,
    }


@router.get("/{period}")
async def get_transform_budget(
    product_id: str,
    project_id: str,
    period: CalendarPeriod,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    await authorize(db, actor, product_id, project_id)
    budget = await configuration(db, actor.org_id, period)
    status = await exposure(db, actor.org_id, period, datetime.now(UTC))
    response.headers["Cache-Control"] = "no-store"
    if budget:
        response.headers["ETag"] = f'"{revision(budget)}"'
    return view(budget, status, actor.org_id, product_id, project_id, period)


@router.put("/{period}")
async def set_transform_budget(
    product_id: str,
    project_id: str,
    period: CalendarPeriod,
    body: TransformBudgetWrite,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
    if_match: str | None = Header(None),
    if_none_match: str | None = Header(None),
):
    await authorize(db, actor, product_id, project_id, write=True)
    if not body.reason.strip():
        raise HTTPException(422, detail={"code": "reason_required"})
    if (if_match is None) == (if_none_match is None) or if_none_match not in {None, "*"}:
        raise HTTPException(428, detail={"code": "budget_precondition_required"})
    await lock_transform_budget(db, actor.org_id)
    budget = await configuration(db, actor.org_id, period)
    if (budget is None and if_none_match != "*") or (budget is not None and if_match != f'"{revision(budget)}"'):
        raise HTTPException(412, detail={"code": "stale_revision"})
    # Read exact current exposure under the same feature lock used by admission.
    # Equality is valid (zero headroom); only an already-exceeded cap is refused.
    now = datetime.now(UTC)
    status = await exposure(db, actor.org_id, period, now)
    if body.budget_amount_usd < status["exposure_usd"]:
        raise HTTPException(409, detail=jsonable_encoder({"code": "transform_budget_below_exposure", **status}))
    previous = str(budget.budget_amount_usd) if budget else None
    if budget is None:
        budget = BudgetConfig(
            org_id=actor.org_id,
            entity_type=ENTITY_TYPE,
            entity_id=ENTITY_ID,
            period_type=period,
            enforcement_mode="hard",
            budget_amount_usd=body.budget_amount_usd,
            updated_at=now,
        )
        db.add(budget)
    else:
        budget.budget_amount_usd = body.budget_amount_usd
        budget.enforcement_mode = "hard"
        budget.updated_at = max(now, aware(budget.updated_at) + timedelta(microseconds=1))
    await db.flush()
    db.add(
        AuditLog(
            org_id=actor.org_id,
            actor_id=actor.user_id,
            event_type="transform_native_budget_changed",
            details={
                "product_id": product_id,
                "project_id": project_id,
                "period_type": period,
                "previous_budget_usd": previous,
                "budget_amount_usd": str(body.budget_amount_usd),
                "exposure_usd": str(status["exposure_usd"]),
                "reason": body.reason.strip(),
                "revision": revision(budget),
            },
        )
    )
    result = view(budget, status, actor.org_id, product_id, project_id, period)
    response.headers["Cache-Control"] = "no-store"
    response.headers["ETag"] = f'"{revision(budget)}"'
    await db.commit()
    return result
