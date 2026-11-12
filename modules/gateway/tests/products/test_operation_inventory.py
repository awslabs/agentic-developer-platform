"""Stored operation observation is scoped, complete and free of side effects."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from src.auth.dependencies import get_current_user
from src.products.models import ProductOperation
from src.shared.models.organization import Organization, TeamMembership, User
from tests.products.membership import add_team_member
from tests.products.test_i01 import REQUEST

pytest_plugins = ("tests.products.test_v09_live_preparation",)


@pytest.mark.asyncio
async def test_inventory_matches_stored_operations_without_contents_or_writes(preparation, test_client, db_session, test_engine):
    await preparation.run()
    operations = (await db_session.scalars(select(ProductOperation).order_by(ProductOperation.id))).all()
    expected = [
        {
            "id": op.id,
            "kind": op.operation,
            "state": op.state,
            "attempt_count": op.attempt_count,
            "callback_sequence": op.callback_sequence,
            "has_provider_operation": op.provider_operation_id is not None,
            "receipt_fingerprint": hashlib.sha256(json.dumps(op.receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if op.receipt is not None
            else None,
        }
        for op in operations
    ]
    statements = []

    def observe(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(test_engine.sync_engine, "before_cursor_execute", observe)
    try:
        response = await test_client.get(preparation.path + "/operations")
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", observe)
    assert response.status_code == 200, response.text
    assert not {"INSERT", "UPDATE", "DELETE"}.intersection(statements)
    body = response.json()
    assert body["items"] == expected and len(expected) == 5
    assert body["visibility"] == "current_actor" and body["state_semantics"] == "stored"
    assert body["next_cursor"] is None and response.headers["Cache-Control"] == "no-store"
    assert all(body[key] == preparation.fixture[key] for key in ("tenant_id", "product_id", "project_id"))
    for private in (preparation.binding["native_id"], "75.00", "Existing proposed cloud plan", "connection-1"):
        assert private not in response.text


@pytest.mark.asyncio
async def test_independent_inventory_reads_every_page_and_detects_new_receipts(preparation, test_client, db_session):
    from tests.e2e.product_onboarding.product_operation_observer import operation_inventory

    await preparation.run()
    arguments = (preparation.provider, preparation.fixture, preparation.record)
    before = await asyncio.to_thread(operation_inventory, *arguments, page_size=1)
    assert before == (await test_client.get(preparation.path + "/operations")).json()["items"]
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.operation == "guideOnboarding"))
    operation.receipt = {**operation.receipt, "private-test-marker": "changed receipt contents"}
    await db_session.commit()
    after = await asyncio.to_thread(operation_inventory, *arguments, page_size=1)
    assert before != after
    changed = [item for item in after if item not in before]
    assert len(changed) == 1 and changed[0]["id"] == operation.id
    assert "changed receipt contents" not in json.dumps(after)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ("pending", "running", "failed", "cancelled", "waiting_external", "succeeded"))
async def test_inventory_preserves_all_stored_states_without_recovery(preparation, test_client, db_session, state):
    await preparation.run()
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.operation == "guideOnboarding"))
    operation.state = state
    operation.receipt = None
    operation.expires_at = datetime(2000, 1, 1, tzinfo=UTC)
    operation.provider_operation_id = "private-provider-operation"
    operation.attempt_count, operation.callback_sequence = 2, 3
    await db_session.commit()
    body = (await test_client.get(preparation.path + "/operations")).json()
    item = next(row for row in body["items"] if row["id"] == operation.id)
    assert item["state"] == state and item["receipt_fingerprint"] is None
    assert item["has_provider_operation"] is True
    assert item["attempt_count"] == 2 and item["callback_sequence"] == 3
    assert "private-provider-operation" not in json.dumps(body)
    await db_session.refresh(operation)
    assert operation.state == state and operation.attempt_count == 2


@pytest.mark.asyncio
async def test_inventory_excludes_other_actor_and_denies_revoked_access(preparation, test_client, db_session, member):
    await preparation.run()
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.operation == "guideOnboarding"))
    operation.actor_id = "another-actor"
    await db_session.commit()
    page = (await test_client.get(preparation.path + "/operations")).json()
    assert operation.id not in [item["id"] for item in page["items"]]
    memberships = (await db_session.scalars(select(TeamMembership).where(TeamMembership.user_id == member.user_id))).all()
    for membership in memberships:
        await db_session.delete(membership)
    await db_session.commit()
    response = await test_client.get(preparation.path + "/operations")
    assert response.status_code == 404 and "items" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ("product", "project"))
async def test_inventory_requires_exact_product_and_project(preparation, test_client, scope):
    await preparation.run()
    path = preparation.path.replace(preparation.fixture[scope + "_id"], str(uuid4()))
    response = await test_client.get(path + "/operations")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_inventory_excludes_real_other_product_and_tenant(preparation, test_client, db_session, app, member):
    await preparation.run()
    original = (await test_client.get(preparation.path + "/operations")).json()
    other = await test_client.post(
        "/v1/products", json={**REQUEST, "name": "Another Product"}, headers={"Idempotency-Key": "operation_inventory_other_product"}
    )
    assert other.status_code == 201, other.text
    assert (await test_client.get(preparation.path + "/operations")).json() == original
    actor = member.model_copy(update={"user_id": "foreign-observer", "org_id": "other-tenant", "team_id": "other-team"})
    db_session.add(Organization(id=actor.org_id, name="Another workspace"))
    db_session.add(User(id=actor.user_id, org_id=actor.org_id, team_id=actor.team_id, email="foreign-observer@example.test", user_kind="human"))
    await add_team_member(db_session, actor)
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: actor
    response = await test_client.get(preparation.path + "/operations")
    assert response.status_code == 404 and "items" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ("limit=0", "limit=101", "cursor=not-a-uuid"))
async def test_inventory_refuses_invalid_pagination(preparation, test_client, query):
    await preparation.run()
    assert (await test_client.get(preparation.path + "/operations?" + query)).status_code == 422
