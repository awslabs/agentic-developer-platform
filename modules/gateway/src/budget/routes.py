"""Budget management REST API routes.

Issue #133: Security Fix - All budget routes now require valid Cognito JWT authentication.
The mock get_current_user() that returned hardcoded user context has been replaced with
real Cognito JWT validation via src.auth.dependencies.get_current_user.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user  # Issue #133: Real Cognito JWT auth

# HTTP router discovery must retain session configuration validation. Headless
# budget consumers import the service without loading this router.
from src.auth.middleware import auth_middleware as _auth_middleware  # noqa: F401
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext
from src.shared.schemas.budget import (
    BudgetResponse,
    BudgetStatusResponse,
    BudgetUsageResponse,
    CostCalculationRequest,
    CostCalculationResponse,
    EntityType,
    PeriodType,
)

from .read_authorization import budget_read_scope
from .service import BudgetService

router = APIRouter(prefix="/budgets", tags=["budgets"])


def get_budget_service(session: AsyncSession = Depends(get_db)) -> BudgetService:
    """Dependency to get budget service instance."""
    return BudgetService(session)


# Issue #133: CRITICAL SECURITY FIX
# The mock get_current_user() that returned hardcoded user context has been REMOVED.
# Authentication is now handled by src.auth.dependencies.get_current_user which
# validates Cognito JWT tokens and extracts real user context from claims.


# Issue #3988 (finding f-d7c2e66a): the four mutating routes that used to live on
# this router — POST "/" (create), PUT "/{budget_id}" (update),
# DELETE "/{budget_id}" (delete) and POST "/record-cost" — have been REMOVED.
#
# They depended only on get_current_user with no role gate, so any authenticated
# org member could delete their org's spend caps or write arbitrary rows into the
# cost ledger. They also had no legitimate caller:
#   * the SPA mutates budgets exclusively through the already-gated admin surface
#     /admin/organizations/{org_id}/budgets (frontend/src/services/budget.ts), and
#   * internal metering calls BudgetService.record_cost() in-process from
#     record_usage() (budget/service.py), never over HTTP.
# Removing the routes eliminates the vulnerability class outright rather than
# gating it. The BudgetService methods themselves are unchanged and still back
# the admin routes.
#
# Read-only routes below are retained, as is POST /calculate-cost (a pure
# pricing calculation with no side effects and no tenant data).


# Budget Read Routes


@router.get("/{budget_id}", response_model=BudgetResponse)
async def get_budget(
    budget_id: str,
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    budget_service: BudgetService = Depends(get_budget_service),
):
    """Retrieve a specific budget configuration."""
    scope = await budget_read_scope(db, current_user)
    budget = await budget_service.get_budget(budget_id, current_user.org_id)
    if not budget:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Budget not found")
    await scope.require(budget.entity_type, budget.entity_id)
    return budget


@router.get("/entity/{entity_type}/{entity_id}", response_model=list[BudgetResponse])
async def get_budgets_for_entity(
    entity_type: EntityType,
    entity_id: str,
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    budget_service: BudgetService = Depends(get_budget_service),
):
    """Get all budget configurations for a specific entity."""
    scope = await budget_read_scope(db, current_user)
    await scope.require(entity_type, entity_id)
    return await budget_service.get_budgets_for_entity(entity_type, entity_id, current_user.org_id)


# Budget Status and Usage Routes


@router.get("/status/{entity_type}/{entity_id}", response_model=BudgetStatusResponse)
async def get_budget_status(
    entity_type: EntityType,
    entity_id: str,
    period_type: PeriodType = Query(..., description="Budget period type"),
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    budget_service: BudgetService = Depends(get_budget_service),
):
    """Get current budget status and usage for an entity."""
    scope = await budget_read_scope(db, current_user)
    await scope.require(entity_type, entity_id)
    status_response = await budget_service.get_budget_status(entity_type, entity_id, period_type, current_user.org_id)
    if not status_response:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Budget not found for {entity_type.value} {entity_id} with period {period_type.value}"
        )
    return status_response


@router.get("/usage/{entity_type}/{entity_id}", response_model=BudgetUsageResponse)
async def get_budget_usage(
    entity_type: EntityType,
    entity_id: str,
    period_type: PeriodType = Query(..., description="Budget period type"),
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    budget_service: BudgetService = Depends(get_budget_service),
):
    """Get usage statistics for an entity's budget."""
    scope = await budget_read_scope(db, current_user)
    await scope.require(entity_type, entity_id)
    usage = await budget_service.get_budget_usage(entity_type, entity_id, period_type, current_user.org_id)
    if not usage:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Usage not found for {entity_type.value} {entity_id} with period {period_type.value}"
        )
    return usage


# Cost Management Routes


@router.post("/calculate-cost", response_model=CostCalculationResponse)
async def calculate_cost(
    request: CostCalculationRequest,
    budget_service: BudgetService = Depends(get_budget_service),
):
    """Calculate the cost for a given model and token usage."""
    return await budget_service.calculate_cost(request)


# Admin and Reporting Routes


@router.get("/summary/{entity_type}/{entity_id}")
async def get_budget_summary(
    entity_type: str,
    entity_id: str,
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    budget_service: BudgetService = Depends(get_budget_service),
):
    """Get comprehensive budget summary including hierarchy and usage."""
    scope = await budget_read_scope(db, current_user)
    await scope.require(entity_type, entity_id)
    return await budget_service.get_budget_summary(entity_type, entity_id, current_user.org_id)


@router.get("/organization/overview")
async def get_organization_budget_overview(
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    budget_service: BudgetService = Depends(get_budget_service),
):
    """Get organization-wide budget overview including all entities."""
    scope = await budget_read_scope(db, current_user)
    overview = await budget_service.get_organization_budget_overview(current_user.org_id)
    overview["entities"] = {
        kind: [row for row in rows if await scope.allows(kind, row["entity_id"])] for kind, rows in overview.get("entities", {}).items()
    }
    overview["alerts"] = [row for row in overview.get("alerts", []) if await scope.allows(row["entity_type"], row["entity_id"])]
    return overview


@router.get("/organization/alerts")
async def get_budget_alerts(
    threshold_percent: float = Query(80.0, ge=0, le=100, description="Alert threshold percentage"),
    current_user: TokenContext = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    budget_service: BudgetService = Depends(get_budget_service),
):
    """Get budget alerts for entities approaching or exceeding their budgets."""
    scope = await budget_read_scope(db, current_user)
    alerts = await budget_service.get_budget_alerts(current_user.org_id, threshold_percent)
    return [row for row in alerts if await scope.allows(row["entity_type"], row["entity_id"])]
