"""Exercise V10 regression requests through real local gateway/database handlers.

Only the deployment, browser and network transports are excluded here; these
tests do not claim deployed rollback or UI acceptance.
"""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import Request
from sqlalchemy import select

from src.auth.dependencies import get_current_user
from src.products.evaluation_cleanup import retire_run_product
from src.products.models import ProductChange, ProductOperation
from src.shared.models.organization import Organization, TeamMembership, User
from tests.products.membership import add_team_member
from tests.products.test_i01 import REQUEST

pytest_plugins = ("tests.products.test_v09_live_preparation",)


@pytest.fixture
async def release_case(preparation, test_client, db_session, app, member, monkeypatch, tmp_path):
    from tests.e2e.product_onboarding.product_v10_release import ReleaseCase

    key = "v10_release_owned_create"
    body = {**REQUEST, "name": "eval-product-product-42-1-v11_release"}
    created = await test_client.post("/v1/products", json=body, headers={"Idempotency-Key": key})
    assert created.status_code == 201, created.text
    fixture = {**preparation.fixture, "product_id": created.json()["product_id"], "project_id": created.json()["project_id"], "intent_key": key}
    manifest = {name: fixture[name] for name in ("tenant_id", "actor_id", "run_id", "source_revision", "product_id", "project_id")}
    manifest["idempotency_key"] = key
    intent = {"idempotency_key": key, "request": body}
    fixture["state_store"] = SimpleNamespace(load=lambda _: (deepcopy(intent), deepcopy(manifest)))
    fixture["foreign"] = {"access_token": "foreign-session"}
    fixture["revoked"] = fixture["owner"]
    foreign = member.model_copy(update={"user_id": "v10-foreign", "org_id": "v10-foreign-tenant", "team_id": "v10-foreign-team"})
    db_session.add(Organization(id=foreign.org_id, name="Other workspace"))
    db_session.add(User(id=foreign.user_id, org_id=foreign.org_id, team_id=foreign.team_id, email="v10-foreign@example.test", user_kind="human"))
    await add_team_member(db_session, foreign)
    await db_session.commit()

    def actor(request: Request):
        return foreign if request.headers.get("Authorization") == "Bearer foreign-session" else member

    app.dependency_overrides[get_current_user] = actor
    provider = preparation.provider
    provider.observer = fixture["observer"]
    instance = ReleaseCase.__new__(ReleaseCase)
    instance.fixture, instance.provider = fixture, provider
    instance.record = preparation.record
    instance.identity = {"run_id": fixture["run_id"], "source_revision": "a" * 40, "requirements_revision": "b" * 40}
    instance.directory = tmp_path
    instance.pass_root = tmp_path
    instance.environment = {"PRODUCT_SUITE_ID": "pass-1-release"}
    instance.requests, instance.snapshots, instance.membership, instance.results = [], [], [], {}
    instance.edit = None
    instance.run = {"fixture": fixture, "record": instance.record}
    return instance, manifest


@pytest.mark.asyncio
async def test_real_access_stale_and_replay_requests_preserve_scope_and_retire_owned_data(
    release_case, preparation, test_client, db_session, member, monkeypatch
):
    case, manifest = release_case
    unrelated = (await test_client.get(preparation.path)).json()
    loop = asyncio.get_running_loop()
    memberships = (await db_session.scalars(select(TeamMembership).where(TeamMembership.user_id == member.user_id))).all()
    values = [{field.name: getattr(item, field.name) for field in item.__table__.columns} for item in memberships]

    async def withdraw():
        for item in memberships:
            await db_session.delete(item)
        await db_session.commit()

    async def restore():
        db_session.add_all([TeamMembership(**value) for value in values])
        await db_session.commit()

    @contextmanager
    def revoked():
        asyncio.run_coroutine_threadsafe(withdraw(), loop).result(timeout=30)
        try:
            yield
        finally:
            asyncio.run_coroutine_threadsafe(restore(), loop).result(timeout=30)

    monkeypatch.setattr(case, "revoke", revoked)
    for name in ("foreign_access", "revoked_access", "stale_revision", "replayed_request"):
        result = await asyncio.to_thread(case.run_regression, name)
        assert result["result"] == "pass" and result["case_id"] == name
    assert [entry["response"]["status"] for entry in case.requests] == [404] * 8 + [200, 412, 201, 200]
    assert (await test_client.get(preparation.path)).json() == unrelated
    operations = (await db_session.scalars(select(ProductOperation).where(ProductOperation.product_id == case.fixture["product_id"]))).all()
    assert sorted(item.operation for item in operations) == ["createProduct", "updateProduct"]
    assert all(item.provider_operation_id is None and item.state == "succeeded" for item in operations)
    history = (await db_session.scalars(select(ProductChange).where(ProductChange.product_id == case.fixture["product_id"]))).all()
    assert len(history) == 2
    snapshots = {item.id: deepcopy(item.snapshot) for item in history}
    receipt = await retire_run_product(db_session, manifest)
    await db_session.commit()
    assert receipt["fixture_removed"] is True
    assert (await test_client.get(preparation.path)).json() == unrelated
    for item in history:
        assert (await db_session.get(ProductChange, (case.fixture["tenant_id"], item.id))).snapshot == snapshots[item.id]


@pytest.mark.asyncio
async def test_disabled_admission_is_proven_by_rejected_write_and_unchanged_state(release_case, monkeypatch):
    case, _ = release_case
    before = await asyncio.to_thread(case.saved)
    state = {"saved_before": before}

    def disable():
        monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "false")
        return {"status": "disabled", "receipt_ref": "offline-command-receipt"}

    case.rollback = SimpleNamespace(disable=disable, record=state)
    result = await asyncio.to_thread(case.disable_admissions)
    assert result["status"] == "disabled"
    assert case.requests[-1]["response"]["status"] == 503
    assert await asyncio.to_thread(case.saved) == before


@pytest.mark.asyncio
async def test_replay_with_changed_request_cannot_pass_release(release_case):
    case, _ = release_case
    await asyncio.to_thread(case.stale)
    case.edit["body"]["purpose"] = "A different request under the original key"
    with pytest.raises(AssertionError, match="original receipt"):
        await asyncio.to_thread(case.replay)
