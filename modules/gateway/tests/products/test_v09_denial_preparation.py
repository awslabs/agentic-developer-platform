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
    assert (await test_client.get(preparation.path)).json() == before
    assert (await test_client.get(session_path)).json() == session
    assert {op.id: op.receipt for op in await db_session.scalars(operations)} == receipts
    assert await asyncio.to_thread(operation_inventory, preparation.provider, preparation.fixture, preparation.record) == inventory
    assert observed["profile_after"] == before and observed["session_after"] == session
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
