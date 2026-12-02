"""Owner reconciliation resumes only the retained review's bounded read work."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from l5_services.models import Run, Work
from l5_services.models.devops_operational_review import DevopsOperationalReviewRun
from sqlalchemy import select

from src.shared.models.vault import CredentialServiceDelegation
from tests.products import test_devops_operational_review_flow as original

l5_owner = original.l5_owner
consent_fixture = original.consent_fixture
review_fixture = original.review_fixture


@pytest.fixture
async def blocked_review(test_client, db_session, review_fixture):
    fixture = review_fixture
    response = await original.create(test_client, fixture)
    assert response.status_code == 200, response.text
    review_id = response.json()["review_id"]
    at = (datetime.now(UTC) + timedelta(minutes=4)).replace(second=0, microsecond=0)
    response = await test_client.post(
        fixture.root + "/" + review_id + "/runs",
        json={"configuration_revision": 1, "scheduled_at": at.isoformat(), "max_cost": "5", "mode": "once"},
        headers={"If-Match": '"' + fixture.version.hash + '"', "Idempotency-Key": "original_review_before_recovery"},
    )
    assert response.status_code == 200, response.text
    run_id = response.json()["run_id"]
    run = await db_session.get(Run, (fixture.binding.tenant_id, run_id), populate_existing=True)
    row = await db_session.get(DevopsOperationalReviewRun, (fixture.binding.tenant_id, run_id), populate_existing=True)
    work = await db_session.scalar(select(Work).where(Work.run_id == run_id))
    work.completed_at = datetime.now(UTC)
    run.state, row.state = "blocked", "blocked"
    row.last_error = {"code": "delegation_denied", "message": "Current work unavailable"}
    run.revision += 1
    await db_session.commit()
    fixture.adapter.reset_mock()
    fixture.run, fixture.row, fixture.work = run, row, work
    fixture.recovery_path = fixture.path + "/devops/runs/" + run_id + "/reconcile"
    return fixture


async def recover(client, fixture, *, reason="Resume the same review's readback", key="same_review_observation_recovery"):
    return await client.post(fixture.recovery_path, json={"reason": reason}, headers={"Idempotency-Key": key})


async def test_reconcile_keeps_original_run_trigger_deadline_consent_and_queues_one_read(test_client, db_session, blocked_review):
    f = blocked_review
    original_pins = deepcopy(f.run.admission)
    deadline, trigger = f.run.deadline_at, f.row.native_trigger_id
    response = await recover(test_client, f)
    assert response.status_code == 202, response.text
    assert response.json()["run_id"] == f.run.run_id and response.json()["state"] == "submitted"
    replay = await recover(test_client, f)
    assert replay.status_code == 202 and replay.json() == response.json()
    work = (await db_session.scalars(select(Work).where(Work.run_id == f.run.run_id).order_by(Work.step))).all()
    assert len(work) == 2 and work[-1].kind == "operational_review" and work[-1].step == 1
    await db_session.refresh(f.run)
    await db_session.refresh(f.row)
    assert f.run.admission == original_pins and f.run.deadline_at == deadline
    assert f.row.native_trigger_id == trigger and f.row.native_task_id is None and f.row.cleanup_state == "pending"
    assert f.run.monitoring["operational_review_recovery"]["previous_error"]["code"] == "delegation_denied"
    f.adapter.asset.assert_called_once()
    f.adapter.trigger.assert_called_once()
    for name in ("create", "create_trigger", "pause_trigger", "collect", "task"):
        getattr(f.adapter, name).assert_not_called()
    conflict = await recover(test_client, f, reason="another request")
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "idempotency_conflict"


@pytest.mark.parametrize(
    "change",
    [
        "parent_revoked",
        "child_revoked",
        "child_revision",
        "child_expired",
        "deadline",
        "polls",
        "invalid_polls",
        "pending",
        "leased",
        "state",
        "definition",
        "owner",
        "paused",
        "native_identity",
    ],
)
async def test_recovery_preserves_native_authority_and_allocation_gates(test_client, db_session, blocked_review, change):
    f = blocked_review
    child = await db_session.get(CredentialServiceDelegation, f.run.admission["delegation_id"])
    if change == "parent_revoked":
        f.parent.revoked_at = datetime.now(UTC)
    elif change == "child_revoked":
        child.revoked_at = datetime.now(UTC)
    elif change == "child_revision":
        child.revision += 1
    elif change == "child_expired":
        child.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    elif change == "deadline":
        f.run.deadline_at = datetime.now(UTC) - timedelta(seconds=1)
    elif change == "polls":
        f.run.admission = {**f.run.admission, "limits": {**f.run.admission["limits"], "max_polls": 1}}
    elif change == "invalid_polls":
        f.run.admission = {**f.run.admission, "limits": {**f.run.admission["limits"], "max_polls": 61}}
    elif change == "pending":
        f.work.completed_at = None
    elif change == "leased":
        f.work.lease_until = datetime.now(UTC) + timedelta(seconds=60)
    elif change == "state":
        f.row.state, f.run.state = "failed", "failed"
    elif change == "definition":
        f.run.admission = {**f.run.admission, "definition_hash": "changed"}
    elif change == "owner":
        f.run.admission = {**f.run.admission, "scope": {**f.run.admission["scope"], "owner_id": "another-owner"}}
    elif change == "paused":
        f.version.settings = {**f.version.settings, "devops": {**f.version.settings["devops"], "paused": True}}
    elif change == "native_identity":
        f.run.native_job_ref = {"record_id": "another-execution", "record_revision": "another-task"}
    await db_session.commit()
    response = await recover(test_client, f)
    assert response.status_code in {403, 404, 409, 410}, response.text
    f.adapter.asset.assert_not_called()
    f.adapter.trigger.assert_not_called()
    assert len((await db_session.scalars(select(Work).where(Work.run_id == f.run.run_id))).all()) == 1


async def test_revocation_during_native_get_prevents_queue_addition(test_client, db_session, blocked_review):
    f = blocked_review
    from src.l5_devops_operational_reviews import OperationalReviewService

    original_authority = OperationalReviewService.authority
    calls = []

    async def revoke_after_get(service, *args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            child = await service.db.get(CredentialServiceDelegation, f.run.admission["delegation_id"])
            child.revoked_at = datetime.now(UTC)
            await service.db.flush()
        return await original_authority(service, *args, **kwargs)

    from unittest.mock import patch

    with patch.object(OperationalReviewService, "authority", revoke_after_get):
        response = await recover(test_client, f)
    assert response.status_code == 403, response.text
    assert len((await db_session.scalars(select(Work).where(Work.run_id == f.run.run_id))).all()) == 1


@pytest.mark.parametrize("actor_changes", [{"account_type": "service"}, {"auth_source": "iam"}, {"token_use": "id"}])
async def test_recovery_requires_current_human_access_jwt(test_client, app, db_session, l5_owner, blocked_review, actor_changes):
    from src.auth.dependencies import get_current_user

    f = blocked_review
    app.dependency_overrides[get_current_user] = lambda: l5_owner.model_copy(update=actor_changes)
    response = await recover(test_client, f)
    assert response.status_code == 404, response.text
    f.adapter.asset.assert_not_called()
    f.adapter.trigger.assert_not_called()
    assert len((await db_session.scalars(select(Work).where(Work.run_id == f.run.run_id))).all()) == 1
