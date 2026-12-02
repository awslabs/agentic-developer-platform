"""Committed receipt observation preserves current scope and never replays writes."""

import asyncio
import hashlib
import json
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from src.auth.dependencies import get_current_user
from src.products.models import ProductOnboardingSession, ProductOperation
from src.shared.models.organization import Organization, TeamMembership, User
from tests.products.membership import add_team_member
from tests.products.test_i07_api import mutation_headers

pytest_plugins = ("tests.products.test_v09_live_preparation",)


async def confirm(preparation, test_client, prepared, key="financial_receipt_confirm_001"):
    result = await test_client.put(
        prepared["session_path"].removeprefix("https://example.test/api") + "/steps/financials",
        json={"action": "confirm", "proposal_id": prepared["proposal_id"], "confirmed_paths": ["/configuration/financials/release_target_date"]},
        headers=mutation_headers(prepared["session_before_confirmation"]["revision"], key),
    )
    assert result.status_code == 200, result.text
    return result.json()


@pytest.mark.asyncio
async def test_committed_confirmation_replay_has_one_redacted_receipt(preparation, test_client, db_session, test_engine):
    prepared = await preparation.run()
    key = "financial_receipt_confirm_001"
    first = await confirm(preparation, test_client, prepared, key)
    assert await confirm(preparation, test_client, prepared, key) == first
    path = preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/receipts"
    statements = []

    def observe(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(test_engine.sync_engine, "before_cursor_execute", observe)
    try:
        response = await test_client.get(path)
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", observe)
    assert response.status_code == 200, response.text
    assert not {"INSERT", "UPDATE", "DELETE"}.intersection(statements)
    payload = response.json()
    assert payload["session_id"] == prepared["session_id"] and payload["next_cursor"] is None
    assert payload["idempotency_fingerprint_algorithm"] == "sha256-json-key-v1"
    assert all(payload[name] == preparation.fixture[name] for name in ("tenant_id", "product_id", "project_id"))
    assert response.headers["Profile-Revision"] == str(first["revision"])
    assert len(payload["items"]) == 2  # The manual seed and the single confirmation.
    saved = [item for item in payload["items"] if item["action"] == "save"]
    confirmations = [item for item in payload["items"] if item["action"] == "confirm"]
    assert len(saved) == len(confirmations) == 1
    assert saved[0]["confirmed_paths"] == []
    committed = await db_session.scalar(select(ProductOperation).where(ProductOperation.id == confirmations[0]["id"]))
    assert committed.operation == "updateStep" and committed.state == "succeeded"
    assert confirmations[0] == {
        "id": committed.id,
        "step_id": "financials",
        "action": "confirm",
        "confirmed_paths": ["/configuration/financials/release_target_date"],
        "idempotency_fingerprint": hashlib.sha256(json.dumps({"key": key}, separators=(",", ":")).encode()).hexdigest(),
        "profile_revision": first["revision"],
    }
    assert set(payload) == {"tenant_id", "product_id", "project_id", "session_id", "items", "next_cursor", "idempotency_fingerprint_algorithm"}
    assert all(set(item) == set(confirmations[0]) for item in payload["items"])
    for hidden in (key, prepared["proposal_id"], preparation.binding["native_id"], "75.00", "Existing proposed cloud plan"):
        assert hidden not in response.text


@pytest.mark.asyncio
async def test_receipt_pages_are_complete_and_exclude_other_operation_kinds(preparation, test_client):
    prepared = await preparation.run()
    await confirm(preparation, test_client, prepared)
    path = preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/receipts"
    first = (await test_client.get(path + "?limit=1")).json()
    assert len(first["items"]) == 1 and first["next_cursor"] == first["items"][0]["id"]
    second = (await test_client.get(path + "?limit=1&cursor=" + first["next_cursor"])).json()
    assert len(second["items"]) == 1 and second["next_cursor"] is None
    all_items = (await test_client.get(path)).json()["items"]
    assert first["items"] + second["items"] == all_items
    assert len({item["id"] for item in all_items}) == 2
    empty = (await test_client.get(path + "?cursor=" + second["items"][0]["id"])).json()
    assert empty["items"] == [] and empty["next_cursor"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ("limit=0", "limit=101", "cursor=abc", "cursor=" + "-" * 36))
async def test_receipt_pagination_is_bounded(preparation, test_client, query):
    prepared = await preparation.run()
    response = await test_client.get(preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/receipts?" + query)
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ("product", "project", "session"))
async def test_receipts_require_exact_scope(preparation, test_client, scope):
    prepared = await preparation.run()
    scope_id = prepared["session_id"] if scope == "session" else preparation.fixture[scope + "_id"]
    path = (preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/receipts").replace(scope_id, str(uuid4()))
    response = await test_client.get(path)
    assert response.status_code == 404
    assert "idempotency_fingerprint" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ("revoked", "other_member", "other_tenant"))
async def test_receipts_recheck_membership_and_session_ownership(preparation, test_client, db_session, app, member, access):
    prepared = await preparation.run()
    if access == "revoked":
        memberships = (await db_session.scalars(select(TeamMembership).where(TeamMembership.user_id == member.user_id))).all()
        for membership in memberships:
            await db_session.delete(membership)
    else:
        actor = member.model_copy(
            update={"user_id": "other-observer", **({"org_id": "other-tenant", "team_id": "other-team"} if access == "other_tenant" else {})}
        )
        if access == "other_tenant":
            db_session.add(Organization(id=actor.org_id, name="Another workspace"))
        db_session.add(User(id=actor.user_id, org_id=actor.org_id, team_id=actor.team_id, email="other-observer@example.test", user_kind="human"))
        await add_team_member(db_session, actor)
        app.dependency_overrides[get_current_user] = lambda: actor
    await db_session.commit()
    response = await test_client.get(preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/receipts")
    assert response.status_code == 404, response.text
    assert "idempotency_fingerprint" not in response.text


@pytest.mark.asyncio
async def test_receipt_observer_correlates_server_history_to_executed_retry(preparation, test_client):
    from tests.e2e.product_onboarding.product_v09_observe import confirmation_receipts

    prepared = await preparation.run()
    arguments = (preparation.provider, preparation.fixture, prepared["session_id"], preparation.record)
    assert await asyncio.to_thread(confirmation_receipts, *arguments) == []
    await confirm(preparation, test_client, prepared)
    # A committed operation alone cannot be attributed to this executed client.
    with pytest.raises(AssertionError, match="no matching executed request"):
        await asyncio.to_thread(confirmation_receipts, *arguments)
    preparation.record.cli_events.append(
        {
            "command": [
                "adp",
                "onboard",
                "step",
                "--product",
                preparation.fixture["product_id"],
                "--project",
                preparation.fixture["project_id"],
                "--session",
                prepared["session_id"],
                "--section",
                "financials",
                "--idempotency-key",
                "financial_receipt_confirm_001",
                "--json",
            ],
            "exit_code": 0,
        }
    )
    receipts = await asyncio.to_thread(confirmation_receipts, *arguments)
    assert len(receipts) == 1 and receipts[0]["idempotency_key"] == "financial_receipt_confirm_001"
    assert receipts[0]["profile_revision"] == prepared["session_before_confirmation"]["revision"] + 1


@pytest.mark.asyncio
async def test_receipt_listing_excludes_uncommitted_operations_and_other_sessions(preparation, test_client, db_session):
    prepared = await preparation.run()
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.operation == "updateStep"))
    original_state, original_session = operation.state, operation.session_id
    path = preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/receipts"
    for state in ("pending", "running", "failed", "cancelled"):
        operation.state = state
        await db_session.commit()
        assert (await test_client.get(path)).json()["items"] == []
    other = ProductOnboardingSession(
        tenant_id=preparation.fixture["tenant_id"],
        product_id=preparation.fixture["product_id"],
        project_id=preparation.fixture["project_id"],
        actor_user_id=preparation.fixture["actor_id"],
        state="cancelled",
        steps={},
        last_product_revision=prepared["session_before_confirmation"]["revision"],
    )
    db_session.add(other)
    await db_session.flush()
    operation.state, operation.session_id = original_state, other.id
    await db_session.commit()
    assert (await test_client.get(path)).json()["items"] == []
    operation.session_id = original_session
    await db_session.commit()
    assert len((await test_client.get(path)).json()["items"]) == 1
