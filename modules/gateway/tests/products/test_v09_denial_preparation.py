# ruff: noqa: F811 -- pytest fixtures are injected by name.
"""Real local API/CLI setup for financial refusals; not live BOLT evidence."""

import asyncio
from copy import deepcopy

import pytest
from sqlalchemy import select

from src.products.evaluation_cleanup import retire_run_product
from src.products.models import ProductOperation
from tests.products.test_i07_api import mutation_headers
from tests.products.test_v09_live_preparation import preparation as preparation

pytest_plugins = ("tests.products.test_i07_api",)


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "expected"), [("stale", 412), ("revoked", 403), ("invalid_period", 422)])
async def test_denial_inputs_produce_real_refusal_without_saved_changes(preparation, test_client, db_session, case, expected):
    from tests.e2e.cli_uplift.product_financials import verify_financial_denial
    from tests.e2e.product_onboarding.product_execution_budget_observer import assert_unfunded_execution_budget, observe_execution_budget
    from tests.e2e.product_onboarding.product_operation_observer import operation_inventory
    from tests.e2e.product_onboarding.product_v09_denial import prepare_denial_input

    prepared = await preparation.run()
    observed = await asyncio.to_thread(
        prepare_denial_input, preparation.provider, preparation.fixture, prepared, "local-cli", {}, preparation.record, case
    )
    session_path = preparation.path + "/onboarding-sessions/" + prepared["session_id"]
    before = (await test_client.get(preparation.path)).json()
    session = (await test_client.get(session_path)).json()
    operations = select(ProductOperation).where(ProductOperation.product_id == preparation.fixture["product_id"])
    receipts = {op.id: deepcopy(op.receipt) for op in await db_session.scalars(operations)}
    inventory = await asyncio.to_thread(operation_inventory, preparation.provider, preparation.fixture, preparation.record)
    budget = await asyncio.to_thread(observe_execution_budget, preparation.provider, preparation.fixture, preparation.record)
    assert_unfunded_execution_budget(budget)
    if case == "invalid_period":
        financials = deepcopy(before["configuration"]["financials"])
        financials["allocations"][0].update(period_start="2027-01-01", period_end="2026-12-31")
        body = {"action": "save", "configuration": {"financials": financials}}
    else:
        body = {"action": "confirm", "proposal_id": prepared["proposal_id"], "confirmed_paths": ["/configuration/financials/release_target_date"]}
    refused = await test_client.put(
        session_path + "/steps/financials", json=body, headers=mutation_headers(session["revision"], preparation.fixture["denial_key"])
    )
    assert refused.status_code == expected, refused.text
    if case == "invalid_period":
        assert refused.json() == {
            "detail": {
                "code": "validation_error",
                "fields": [{"field": "body.configuration.financials.allocations.0", "reason": "value_error"}],
            }
        }
    after = (await test_client.get(preparation.path)).json()
    resumed = (await test_client.get(session_path)).json()
    assert after == before
    assert resumed == session
    assert {op.id: op.receipt for op in await db_session.scalars(operations)} == receipts
    after_operations = await asyncio.to_thread(operation_inventory, preparation.provider, preparation.fixture, preparation.record)
    after_budget = await asyncio.to_thread(observe_execution_budget, preparation.provider, preparation.fixture, preparation.record)
    # Only the remote document read is a local fixture; the Profile, operation
    # inventory and accounting below come from the actual API/database handlers.
    document = {"sha256": "a" * 64}
    verify_financial_denial(
        {"profile": before, "session": session, "operations": inventory, "execution_budget": budget, "source_document": document},
        {"status": refused.status_code, "body": refused.json()},
        {"profile": after, "session": resumed, "operations": after_operations, "execution_budget": after_budget, "source_document": document},
        case=case,
        source_markers=[prepared["binding"]["native_id"]],
    )
    assert observed["profile_after"] == before and observed["session_after"] == session
    assert len(preparation.record.reads) < 50
    assert preparation.reader.await_count == 1
    receipt = await retire_run_product(db_session, preparation.manifest)
    await db_session.commit()
    assert receipt["fixture_removed"] is True


@pytest.mark.asyncio
async def test_denial_setup_refuses_foreign_binding_before_writing(preparation, db_session):
    from tests.e2e.product_onboarding.product_v09_denial import prepare_denial_input

    prepared = await preparation.run()
    prepared["binding"] = {**prepared["binding"], "id": "foreign-binding"}
    before = {op.id for op in await db_session.scalars(select(ProductOperation))}
    with pytest.raises(ValueError, match="owned active document"):
        await asyncio.to_thread(
            prepare_denial_input, preparation.provider, preparation.fixture, prepared, "local-cli", {}, preparation.record, "revoked"
        )
    assert {op.id for op in await db_session.scalars(select(ProductOperation))} == before


@pytest.mark.asyncio
async def test_denial_setup_does_not_fabricate_expiry(preparation):
    from tests.e2e.product_onboarding.product_v09_denial import prepare_denial_input

    with pytest.raises(ValueError, match="cannot manufacture an expired response"):
        prepare_denial_input(preparation.provider, preparation.fixture, {}, "local-cli", {}, preparation.record, "expired")
    assert preparation.record.cli_events == [] and preparation.reader.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("effect", ["limit", "usage", "zero_cost_usage"])
async def test_execution_observer_detects_real_saved_funding_and_usage(preparation, db_session, effect):
    from decimal import Decimal

    from src.shared.models.budget import BudgetConfig
    from src.shared.models.usage import UsageLog
    from tests.e2e.product_onboarding.product_execution_budget_observer import assert_unfunded_execution_budget, observe_execution_budget

    fixture = preparation.fixture
    before = await asyncio.to_thread(observe_execution_budget, preparation.provider, fixture, preparation.record)
    assert_unfunded_execution_budget(before)
    if effect == "limit":
        db_session.add(
            BudgetConfig(
                org_id=fixture["tenant_id"],
                entity_type="project",
                entity_id=fixture["project_id"],
                period_type="run",
                enforcement_mode="hard",
                budget_amount_usd=Decimal("75.00"),
            )
        )
    else:
        db_session.add(
            UsageLog(
                org_id=fixture["tenant_id"],
                user_id=fixture["actor_id"],
                department_id="fixture-department",
                team_id="fixture-team",
                model="fixture-model",
                input_tokens=1,
                output_tokens=1,
                latency_ms=1,
                status_code=200,
                cost_usd=Decimal("0.01" if effect == "usage" else "0"),
                product_id=fixture["product_id"],
                project_id=fixture["project_id"],
                agent_run_id="fixture-run",
            )
        )
    await db_session.commit()
    after = await asyncio.to_thread(observe_execution_budget, preparation.provider, fixture, preparation.record)
    assert after != before
    with pytest.raises(AssertionError, match="execution|metered"):
        assert_unfunded_execution_budget(after)
