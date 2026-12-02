"""A real imported proposal expires under the owned fixture's retirement guard."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from src.products.evaluation_cleanup import FixtureOwnershipError, retire_run_product
from src.products.evaluation_proposal_expiry import expire_owned_proposal
from src.products.models import ProductOnboardingSession, ProductOperation
from tests.products.test_i07_api import mutation_headers

pytest_plugins = ("tests.products.test_v09_live_preparation", "tests.products.test_evaluation_cleanup_routes")


def selection(prepared):
    return {
        "session_id": prepared["session_id"],
        "proposal_id": prepared["proposal_id"],
        "revision": prepared["profile_before_confirmation"]["revision"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", ["financial_expired"], indirect=True)
async def test_existing_protected_retirement_route_records_only_proposal_expiry(preparation, context, test_client):
    prepared = await preparation.run()
    client, _, db = context
    await db.commit()
    response = await client.post(
        "/internal/v1/product-evaluation/retire",
        json={
            **preparation.manifest,
            "proposal_retirement": selection(prepared),
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "expired" and "fixture_removed" not in response.json()
    assert "75.00" not in response.text and preparation.binding["native_id"] not in response.text
    assert (await test_client.get(preparation.path)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ({"expires_at": "2000-01-01T00:00:00Z"}, {"revision": True}, {"configuration": {}}))
async def test_caller_cannot_set_clock_or_proposal_values(context, extra):
    client, _, _ = context
    response = await client.post(
        "/internal/v1/product-evaluation/retire",
        json={
            "tenant_id": "fixture-tenant",
            "actor_id": "fixture-owner",
            "run_id": "product-42-1",
            "source_revision": "a" * 40,
            "idempotency_key": "fixture-create-key",
            "proposal_retirement": {"session_id": "session", "proposal_id": "proposal", "revision": 1, **extra},
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", ["financial_expired"], indirect=True)
async def test_expiry_records_real_control_and_normal_client_is_denied(preparation, test_client, db_session):
    prepared = await preparation.run()
    profile = (await test_client.get(preparation.path)).json()
    session = await db_session.scalar(select(ProductOnboardingSession))
    proposal = deepcopy(session.proposals[0])
    request = selection(prepared)
    receipt = await expire_owned_proposal(db_session, preparation.manifest, request)
    await db_session.commit()
    assert receipt["status"] == "expired"
    assert datetime.fromisoformat(receipt["expires_at"].replace("Z", "+00:00")) <= datetime.now(UTC)
    assert session.proposals == [{**proposal, "expires_at": receipt["expires_at"]}]
    assert session.state == "open"
    assert await expire_owned_proposal(db_session, preparation.manifest, request) == receipt
    await db_session.commit()
    controls = (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "expireFixtureProposal"))).all()
    assert len(controls) == 1 and controls[0].receipt == receipt
    after = (await test_client.get(preparation.path)).json()
    assert after == profile
    path = preparation.path + "/onboarding-sessions/" + session.id
    before = (await test_client.get(path)).json()
    assert before["proposals"] == []
    operations = {op.id: deepcopy(op.receipt) for op in await db_session.scalars(select(ProductOperation))}
    refused = await test_client.put(
        path + "/steps/financials",
        json={
            "action": "confirm",
            "proposal_id": proposal["id"],
            "confirmed_paths": ["/configuration/financials/release_target_date"],
        },
        headers=mutation_headers(profile["revision"], "expired_proposal_confirmation"),
    )
    assert refused.status_code == 410 and refused.json()["detail"]["code"] == "proposal_expired"
    assert (await test_client.get(preparation.path)).json() == after
    assert (await test_client.get(path)).json() == before
    assert {op.id: op.receipt for op in await db_session.scalars(select(ProductOperation))} == operations
    retired = await retire_run_product(db_session, preparation.manifest)
    await db_session.commit()
    assert retired["fixture_removed"] is True
    assert await retire_run_product(db_session, preparation.manifest) == retired


@pytest.mark.asyncio
async def test_other_fixture_cannot_expire_a_proposal(preparation, db_session):
    prepared = await preparation.run()
    session = await db_session.scalar(select(ProductOnboardingSession))
    proposals = deepcopy(session.proposals)
    with pytest.raises(FixtureOwnershipError, match="owned expiry fixture"):
        await expire_owned_proposal(db_session, preparation.manifest, selection(prepared))
    assert session.proposals == proposals


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", ["financial_expired"], indirect=True)
@pytest.mark.parametrize("fault", ("wrong_session", "wrong_proposal", "stale_revision", "wrong_product", "wrong_actor", "missing_import"))
async def test_expiry_refuses_other_scope_and_non_imported_proposals(preparation, db_session, fault):
    prepared = await preparation.run()
    session = await db_session.scalar(select(ProductOnboardingSession))
    proposals = deepcopy(session.proposals)
    request, manifest = selection(prepared), deepcopy(preparation.manifest)
    if fault.startswith("wrong_"):
        key = fault.removeprefix("wrong_") + "_id"
        (request if key in request else manifest)[key] = "foreign"
    elif fault == "stale_revision":
        request["revision"] -= 1
    else:
        imported = await db_session.scalar(select(ProductOperation).where(ProductOperation.operation == "guideOnboarding"))
        imported.receipt = {**imported.receipt, "proposal_ids": []}
        await db_session.commit()
    with pytest.raises(FixtureOwnershipError):
        await expire_owned_proposal(db_session, manifest, request)
    assert session.proposals == proposals
    assert not (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "expireFixtureProposal"))).all()


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", ["financial_expired"], indirect=True)
async def test_expiry_receipt_cannot_hide_changed_source_values(preparation, db_session):
    prepared = await preparation.run()
    receipt = await expire_owned_proposal(db_session, preparation.manifest, selection(prepared))
    await db_session.commit()
    session = await db_session.scalar(select(ProductOnboardingSession))
    changed = deepcopy(session.proposals)
    changed[0]["configuration"]["financials"]["release_target_date"] = "2028-01-01"
    session.proposals = changed
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError, match="expiry receipt changed"):
        await expire_owned_proposal(db_session, preparation.manifest, selection(prepared))
    assert session.proposals[0]["expires_at"] == receipt["expires_at"]
    with pytest.raises(FixtureOwnershipError, match="expiry receipt changed"):
        await retire_run_product(db_session, preparation.manifest)


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", ["financial_expired"], indirect=True)
async def test_live_adapter_recovers_lost_expiry_response_from_same_stored_operation(preparation, context):
    from tests.e2e.product_onboarding.product_v09_denial import prepare_denial_input

    prepared = await preparation.run()
    client, _, db = context
    provider = preparation.provider
    document = {"cases": {"financial_expired": {"manifest": deepcopy(preparation.manifest), "document": {"owned": True}}}}
    provider.state = SimpleNamespace(document=document)
    provider.state.save = lambda value: setattr(provider.state, "document", deepcopy(value))
    provider.binding = preparation.fixture
    loop = asyncio.get_running_loop()
    calls = []

    async def retire(body):
        # Separate HTTP requests share the database fixture in this local test.
        await db.commit()
        result = await client.post("/internal/v1/product-evaluation/retire", json=body)
        assert result.status_code == 200, result.text
        calls.append(deepcopy(body))
        if len(calls) == 1:
            raise TimeoutError("lost committed expiry response")
        return result.json()

    provider.retire = lambda body: asyncio.run_coroutine_threadsafe(retire(body), loop).result(timeout=30)
    args = (provider, preparation.fixture, prepared, "local-cli", {}, preparation.record, "expired")
    with pytest.raises(TimeoutError, match="lost committed"):
        await asyncio.to_thread(prepare_denial_input, *args)
    assert provider.state.document["cases"]["financial_expired"]["proposal_retirement"]["receipt"] is None
    result = await asyncio.to_thread(prepare_denial_input, *args)
    assert calls[0] == calls[1]
    assert result["case"] == "expired" and result["control_receipt"]["status"] == "expired"
    assert result["profile_before"] == result["profile_after"] and result["session_after"]["proposals"] == []
    controls = (await db.scalars(select(ProductOperation).where(ProductOperation.operation == "expireFixtureProposal"))).all()
    assert len(controls) == 1 and controls[0].receipt == result["control_receipt"]
    assert provider.state.document["cases"]["financial_expired"]["proposal_retirement"]["receipt"] == result["control_receipt"]
    assert preparation.reader.await_count == 1
