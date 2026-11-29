"""Automatic investigations cannot consume another Product or org allowance."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import func, select

from src.budget import devops_budget as budget
from src.budget.native_service_budget import policy_reference
from src.products import devops_budget_routes as routes
from src.shared.models.budget import BudgetConfig
from tests.l5.test_well_architected_native_budget import NOW, SCOPE, admitted_run
from tests.l5.test_well_architected_native_budget import sessions as sessions

__all__ = ["sessions"]


async def incident(db, amount="4", **kwargs):
    run = await admitted_run(db, service="devops", amount=amount, **kwargs)
    run.admission = {**run.admission, "causal_origin": "incident"}
    await db.flush()
    return run


async def test_only_selected_automatic_investigations_count_and_replay_has_no_new_charge(sessions):
    async with sessions() as db:
        run = await incident(db)
        await admitted_run(db, service="devops", amount="999")  # Manual investigation.
        await incident(db, amount="999", scope={**SCOPE, "product_id": "other"})
        row = BudgetConfig(
            org_id=SCOPE["tenant_id"],
            entity_type="native_service",
            entity_id=budget.entity_id(SCOPE),
            period_type="daily",
            enforcement_mode="hard",
            budget_amount_usd=Decimal("5"),
            updated_at=NOW,
        )
        db.add(row)
        await db.flush()
        assert (await budget.exposure(db, SCOPE, "daily", NOW))["exposure_usd"] == 4
        limits = {"max_cost": "1", "policy_ref": policy_reference(row, SCOPE["project_id"])}
        assert await budget.require_devops_budget(db, limits, SCOPE, NOW, AsyncMock(return_value=None)) is None
        with pytest.raises(HTTPException) as error:
            await budget.require_devops_budget(db, {**limits, "max_cost": "1.01"}, SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "budget_exhausted"
        await db.delete(row)
        await db.flush()
        assert await budget.require_devops_budget(db, limits, SCOPE, NOW, AsyncMock(return_value=run)) is run


async def test_hard_write_reads_exposure_and_never_writes_org_row(sessions, monkeypatch):
    monkeypatch.setattr(routes, "authorize", AsyncMock(return_value=SCOPE))
    actor = SimpleNamespace(org_id=SCOPE["tenant_id"], user_id="owner")
    async with sessions() as db:
        await incident(db, admitted=datetime.now(UTC) - timedelta(minutes=1))
        body = routes.DevopsBudgetWrite(budget_amount_usd=Decimal("3"), reason="Automatic incidents only")
        with pytest.raises(HTTPException) as error:
            await routes.set_devops_budget("product-one", "project-one", "daily", body, Response(), db, actor, None, "*")
        assert error.value.detail["code"] == "devops_budget_below_exposure"
        assert await db.scalar(select(func.count()).select_from(BudgetConfig)) == 0
        result = await routes.set_devops_budget(
            "product-one", "project-one", "daily", body.model_copy(update={"budget_amount_usd": Decimal("5")}), Response(), db, actor, None, "*"
        )
        assert result["entity_type"] == "native_service" and result["entity_id"] == budget.entity_id(SCOPE)
        assert result["remaining_allowance_usd"] == 1
        assert await db.scalar(select(func.count()).select_from(BudgetConfig).where(BudgetConfig.entity_type == "org")) == 0


async def test_operational_reviews_share_product_devops_budget_and_keep_unknown_prior_period_exposure(sessions):
    async with sessions() as db:
        run = await admitted_run(db, service="devops", amount="6", admitted=NOW - timedelta(days=1))
        run.admission = {**run.admission, "causal_origin": "operational_review"}
        run.state, run.provider_state = "outcome_unknown", "unknown"
        await incident(db, amount="4")
        unrelated = await admitted_run(db, service="devops", amount="900", scope={**SCOPE, "product_id": "unrelated"})
        unrelated.admission = {**unrelated.admission, "causal_origin": "operational_review"}
        await db.flush()
        assert (await budget.exposure(db, SCOPE, "daily", NOW))["exposure_usd"] == 10
        assert await db.scalar(select(func.count()).select_from(BudgetConfig)) == 0
