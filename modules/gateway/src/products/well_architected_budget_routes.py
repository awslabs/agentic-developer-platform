"""Author only the selected Product project's Well-Architected allowance."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.budget.native_service_budget import ENTITY_TYPE, aware, policy_reference, revision
from src.budget.well_architected_budget import SERVICE_ID, configuration, entity_id, exposure, lock_well_architected_budget
from src.products.budget_routes import accessible_project
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.budget import BudgetConfig
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/services/well_architected/budget", tags=["products"])
CalendarPeriod = Literal["daily", "weekly", "monthly"]


class WellArchitectedBudgetWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    budget_amount_usd: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    reason: str = Field(min_length=1, max_length=500)


async def authorize(db, actor, product_id, project_id, *, write=False):
    if actor.account_type != "human" or not actor.org_id:
        raise HTTPException(403, detail={"code": "well_architected_budget_forbidden"})
    product, _, _, _ = await accessible_project(db, actor, project_id, write=write)
    if product.id != product_id:
        raise HTTPException(404, detail={"code": "not_found"})
    return {"tenant_id": actor.org_id, "product_id": product_id, "project_id": project_id}


def view(budget, status, scope, period):
    amount = budget.budget_amount_usd if budget else None
    return {
        **scope,
        "service_id": SERVICE_ID,
        "entity_type": ENTITY_TYPE,
        "entity_id": entity_id(scope),
        "scope": "product_project_native_service",
        "period_type": period,
        "budget_amount_usd": amount,
        "enforcement_mode": "hard",
        "remaining_allowance_usd": max(Decimal(0), amount - status["exposure_usd"]) if amount is not None else None,
        "budget_exceeded": amount is not None and status["exposure_usd"] > amount,
        "policy_ref": policy_reference(budget, scope["project_id"]) if budget else None,
        "accounting_basis": "admitted_upper_allowances_and_active_or_unknown_carryover",
        **status,
    }


@router.get("/{period}")
async def get_well_architected_budget(
    product_id: str,
    project_id: str,
    period: CalendarPeriod,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    scope = await authorize(db, actor, product_id, project_id)
    budget = await configuration(db, scope, period)
    status = await exposure(db, scope, period, datetime.now(UTC))
    response.headers["Cache-Control"] = "no-store"
    if budget:
        response.headers["ETag"] = f'"{revision(budget)}"'
    return view(budget, status, scope, period)


@router.put("/{period}")
async def set_well_architected_budget(
    product_id: str,
    project_id: str,
    period: CalendarPeriod,
    body: WellArchitectedBudgetWrite,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
    if_match: str | None = Header(None),
    if_none_match: str | None = Header(None),
):
    scope = await authorize(db, actor, product_id, project_id, write=True)
    if not body.reason.strip():
        raise HTTPException(422, detail={"code": "reason_required"})
    if (if_match is None) == (if_none_match is None) or if_none_match not in {None, "*"}:
        raise HTTPException(428, detail={"code": "budget_precondition_required"})
    await lock_well_architected_budget(db, scope)
    budget = await configuration(db, scope, period)
    if (budget is None and if_none_match != "*") or (budget is not None and if_match != f'"{revision(budget)}"'):
        raise HTTPException(412, detail={"code": "stale_revision"})
    now = datetime.now(UTC)
    status = await exposure(db, scope, period, now)
    if body.budget_amount_usd < status["exposure_usd"]:
        raise HTTPException(409, detail=jsonable_encoder({"code": "well_architected_budget_below_exposure", **status}))
    previous = str(budget.budget_amount_usd) if budget else None
    if budget is None:
        budget = BudgetConfig(
            org_id=actor.org_id,
            entity_type=ENTITY_TYPE,
            entity_id=entity_id(scope),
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
            event_type="well_architected_native_budget_changed",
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
    result = view(budget, status, scope, period)
    response.headers["Cache-Control"] = "no-store"
    response.headers["ETag"] = f'"{revision(budget)}"'
    await db.commit()
    return result
