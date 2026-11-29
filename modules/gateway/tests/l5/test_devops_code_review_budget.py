"""Code-risk reviews use the Product feature allowance and retain native uncertainty."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from l5_services.models.evidence import ProviderObservation
from sqlalchemy import func, select

from src import l5_integration
from src.budget import devops_budget as budget
from src.budget.native_service_budget import policy_reference
from src.shared.models.budget import BudgetConfig, BudgetUsage
from tests.l5.test_well_architected_native_budget import NOW, SCOPE, admitted_run
from tests.l5.test_well_architected_native_budget import sessions as sessions

__all__ = ["sessions"]

CODE_REVIEW_INPUT = {
    "service_id": "devops",
    "capability": "release_readiness",
    "devops_input": {
        "kind": "release_readiness",
        "code_review": {"change_number": 2, "review_depth": "verification-testing"},
    },
}


async def code_review(db, **kwargs):
    run = await admitted_run(db, service="devops", **kwargs)
    run.input = CODE_REVIEW_INPUT
    run.admission = {**run.admission, "causal_origin": "manual"}
    await db.flush()
    return run


@pytest.mark.parametrize("operation", ["submit", "retry"])
async def test_gateway_selects_feature_budget_for_original_code_review_input(monkeypatch, operation):
    db = SimpleNamespace(bind=None, get=AsyncMock(return_value=None))
    actor = SimpleNamespace(org_id="tenant", user_id="owner", account_type="human")
    backend = l5_integration.GatewayConfigurationBackend(db, actor, publish=AsyncMock())
    backend.admission_authority = AsyncMock(return_value=({}, SimpleNamespace()))
    backend.get_run = AsyncMock()
    original = SimpleNamespace(input=CODE_REVIEW_INPUT, admission={"delegation_id": "grant"})
    store = SimpleNamespace(owned=AsyncMock(return_value=original), retryable=AsyncMock(), receipt_key=lambda *args: args)
    backend.run_store = AsyncMock(return_value=store)
    dispatch = AsyncMock(return_value=original)
    monkeypatch.setattr(l5_integration, "submit_and_dispatch" if operation == "submit" else "retry_and_dispatch", dispatch)
    if operation == "submit":
        result = await backend.submit("product", "project", "devops", original.input, "key")
    else:
        result = await backend.retry_run("product", "project", "devops", "previous-run", "Retry", "key")
    assert result is original
    assert dispatch.await_args.kwargs["budget_guard"] is budget.require_devops_budget


@pytest.mark.parametrize(
    "run_input",
    [
        None,
        {"capability": "investigation"},
        {"capability": "release_verification"},
        {"capability": "release_readiness"},
        {"capability": "release_readiness", "devops_input": {"kind": "release_readiness"}},
        {"capability": "release_readiness", "devops_input": {"kind": "release_readiness", "code_review": None}},
        {"capability": "release_readiness", "devops_input": {"kind": "release_verification", "code_review": {}}},
    ],
)
def test_other_devops_paths_preserve_existing_guard(run_input):
    backend = l5_integration.GatewayConfigurationBackend.__new__(l5_integration.GatewayConfigurationBackend)
    assert backend.budget_guard("devops", run_input) == backend._require_devops_budget
    assert backend.budget_guard("finops", CODE_REVIEW_INPUT) == backend._require_devops_budget


async def test_code_review_shares_feature_exposure_without_org_budget_and_replay_never_recharges(sessions):
    async with sessions() as db:
        original = await code_review(db, amount="4")
        for origin in ("incident", "operational_review"):
            run = await admitted_run(db, service="devops", amount="2")
            run.admission = {**run.admission, "causal_origin": origin}
        await code_review(db, amount="999", scope={**SCOPE, "product_id": "other-product"})
        await code_review(db, amount="999", origin="native")
        for run_input in (
            {"service_id": "devops", "capability": "investigation"},
            {"service_id": "devops", "capability": "release_readiness", "devops_input": {"kind": "release_readiness"}},
            {"service_id": "devops", "capability": "release_readiness", "devops_input": {"kind": "release_readiness", "code_review": None}},
        ):
            legacy = await admitted_run(db, service="devops", amount="999")
            legacy.input = run_input
            legacy.admission = {**legacy.admission, "causal_origin": "manual"}
        row = BudgetConfig(
            org_id=SCOPE["tenant_id"],
            entity_type="native_service",
            entity_id=budget.entity_id(SCOPE),
            period_type="daily",
            enforcement_mode="hard",
            budget_amount_usd=Decimal("10"),
            updated_at=NOW,
        )
        db.add(row)
        db.add(
            BudgetUsage(
                org_id=SCOPE["tenant_id"],
                entity_type="org",
                entity_id=SCOPE["tenant_id"],
                period_type="daily",
                period_start=NOW.date(),
                total_cost_usd=Decimal("9999"),
            )
        )
        await db.flush()
        exposure = await budget.exposure(db, SCOPE, "daily", NOW)
        assert exposure["exposure_usd"] == 8 and exposure["current_period_admissions"] == 3
        limits = {"max_cost": "2", "policy_ref": policy_reference(row, SCOPE["project_id"])}
        assert await budget.require_devops_budget(db, limits, SCOPE, NOW, AsyncMock(return_value=None)) is None
        with pytest.raises(HTTPException) as error:
            await budget.require_devops_budget(db, {**limits, "max_cost": "2.01"}, SCOPE, NOW, AsyncMock(return_value=None))
        assert error.value.detail["code"] == "budget_exhausted"
        await db.delete(row)
        await db.flush()
        assert await budget.require_devops_budget(db, limits, SCOPE, NOW, AsyncMock(return_value=original)) is original
        assert await db.scalar(select(func.count()).select_from(BudgetConfig).where(BudgetConfig.entity_type == "org")) == 0


async def test_previous_period_code_reviews_remain_reserved_until_matching_native_completion(sessions):
    previous = NOW - timedelta(days=1)
    async with sessions() as db:
        await code_review(db, amount="3", admitted=previous)
        completed = await code_review(db, amount="2", admitted=previous)
        native = {
            "tenant_id": SCOPE["tenant_id"],
            "project_id": SCOPE["project_id"],
            "record_id": "native-task",
            "record_revision": "native-execution",
        }
        completed.native_job_ref, completed.provider_state = native, "completed"
        db.add(
            ProviderObservation(
                tenant_id=completed.tenant_id,
                observation_id=str(uuid4()),
                run_id=completed.run_id,
                work_id=str(uuid4()),
                observed_at=previous + timedelta(minutes=1),
                payload={"native_job_ref": native, "outcome": "completed", "status": "COMPLETED"},
            )
        )
        await db.flush()
        exposure = await budget.exposure(db, SCOPE, "daily", NOW)
        assert exposure["retained_allowance_usd"] == 3
        assert exposure["historical_terminal_allowance_usd"] == 2
        assert exposure["observed_native_cost_usd"] is None
