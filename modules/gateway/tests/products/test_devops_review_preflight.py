"""New admission observes expired predecessors without rewriting their history."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from l5_services.adapters.devops.operational_reviews import OperationalReviewAdapter
from l5_services.devops.operational_reviews import canonical_digest, scheduled_expression
from l5_services.models import AssessmentResult, Run, Work
from l5_services.models.devops_operational_review import DevopsOperationalReviewRun
from sqlalchemy import func, inspect, select

from src.l5_devops_operational_reviews import native_policy
from src.shared.models.budget import BudgetConfig
from src.shared.models.vault import CredentialServiceDelegation
from tests.products import test_devops_operational_review_flow as original

l5_owner = original.l5_owner
consent_fixture = original.consent_fixture
review_fixture = original.review_fixture


async def schedule(client, fixture, *, key="new_review_after_expired_original"):
    return await client.post(
        fixture.schedule_path,
        json={"configuration_revision": 1, "scheduled_at": fixture.next_at.isoformat(), "max_cost": "5", "mode": "once"},
        headers={"If-Match": '"' + fixture.version.hash + '"', "Idempotency-Key": key},
    )


async def snapshots(db, *rows):
    result = []
    for row in rows:
        await db.refresh(row)
        result.append(deepcopy({column.key: getattr(row, column.key) for column in inspect(type(row)).columns}))
    return result


@pytest.fixture
async def expired_review(test_client, db_session, review_fixture, monkeypatch):
    f = review_fixture
    created = await original.create(test_client, f)
    assert created.status_code == 200, created.text
    f.review_id = created.json()["review_id"]
    f.schedule_path = f.root + "/" + f.review_id + "/runs"
    f.next_at = (datetime.now(UTC) + timedelta(minutes=4)).replace(second=0, microsecond=0)
    response = await schedule(test_client, f, key="first_review_before_expiry")
    assert response.status_code == 200, response.text
    f.run = await db_session.get(Run, (f.binding.tenant_id, response.json()["run_id"]), populate_existing=True)
    f.row = await db_session.get(DevopsOperationalReviewRun, (f.binding.tenant_id, f.run.run_id), populate_existing=True)
    f.work = await db_session.scalar(select(Work).where(Work.run_id == f.run.run_id))
    f.old_parent = f.parent
    f.old_child = await db_session.get(CredentialServiceDelegation, f.run.admission["delegation_id"])
    past = (datetime.now(UTC) - timedelta(minutes=90)).replace(second=0, microsecond=0)
    f.row.scheduled_at = past
    f.row.request = {**f.row.request, "scheduled_at": past.isoformat()}
    f.row.request_hash = canonical_digest(f.row.request)
    f.row.native_task_id, f.row.native_execution_id = "prior-task", "prior-execution"
    f.run.deadline_at = past + timedelta(minutes=75)
    f.run.admission = {**f.run.admission, "scheduled_at": past.isoformat(), "admitted_at": (past - timedelta(minutes=4)).isoformat()}
    f.run.native_job_ref = {
        "tenant_id": f.run.tenant_id,
        "project_id": f.run.project_id,
        "source_connection_id": f.reference["source_connection_id"],
        "record_type": "native_job",
        "record_id": "prior-execution",
        "record_revision": "prior-task",
    }
    f.run.state, f.row.state = "blocked", "blocked"
    f.run.next_check_at = None
    f.row.last_error = {"code": "delegation_denied", "message": "Original failure retained"}
    f.work.completed_at = past + timedelta(minutes=70)
    f.old_parent.revoked_at = past + timedelta(minutes=76)
    f.old_parent.revision += 1
    f.old_child.expires_at = f.run.deadline_at
    await db_session.commit()
    preview = await test_client.get(f.path + "/devops/delegation-scope", params={"binding_id": f.binding.binding_id})
    assert preview.status_code == 200, preview.text
    response = await test_client.post(
        f.path + "/devops/delegations",
        json={
            "scope_digest": preview.json()["scope_digest"],
            "binding_id": f.binding.binding_id,
            "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        },
        headers={"If-Match": preview.headers["etag"], "Idempotency-Key": "separately_authorized_next_review"},
    )
    assert response.status_code == 200, response.text
    f.parent = await db_session.get(CredentialServiceDelegation, response.json()["delegation_id"], populate_existing=True)
    space = f.binding.native_resource_ref["record_id"]
    space_arn = "arn:aws:aidevops:us-east-1:123456789012:agentspace/" + space
    f.native = Mock()
    f.reader = OperationalReviewAdapter(f.native, space, space_arn=space_arn)
    f.reader.asset = Mock(return_value=f.adapter.create.return_value)
    f.native.get_trigger.return_value = {
        "trigger": {
            "triggerId": "trigger",
            "agentSpaceId": space,
            "type": "TIME_BASED",
            "condition": {"schedule": {"expression": scheduled_expression(past, datetime.now(UTC), admission=False)}},
            "action": {"actionType": "create:task", "task": {"agent": "custom:asset"}},
            "status": "Active",
        }
    }
    f.native.list_goals.return_value = {
        "goals": [{"goalId": "trigger", "agentSpaceArn": space_arn, "goalType": "CUSTOMER_DEFINED", "lastTaskId": "prior-task"}]
    }
    f.native.get_backlog_task.return_value = {
        "task": {"agentSpaceId": space, "taskId": "prior-task", "taskType": "CUSTOM", "executionId": "prior-execution", "status": "COMPLETED"}
    }
    f.adapter.reset_mock()
    f.adapter.observe_retired_invocation.side_effect = f.reader.observe_retired_invocation
    f.publisher.reset_mock()
    f.adapters = AsyncMock(return_value=f.adapter)
    monkeypatch.setattr("src.l5_devops_operational_reviews.OperationalReviewService.adapter", f.adapters)
    return f


@pytest.mark.parametrize(
    ("run_state", "row_state", "trigger_status"),
    [
        ("blocked", "blocked", "Active"),
        ("expired", "observation_expired", "Inactive"),
    ],
)
async def test_new_schedule_retains_original_failure_and_revoked_authority_unchanged(
    test_client, db_session, expired_review, run_state, row_state, trigger_status
):
    f = expired_review
    f.run.state, f.row.state = run_state, row_state
    f.native.get_trigger.return_value["trigger"]["status"] = trigger_status
    await db_session.commit()
    protected = (f.run, f.row, f.work, f.old_parent, f.old_child)
    before = await snapshots(db_session, *protected)
    response = await schedule(test_client, f)
    assert response.status_code == 200, response.text
    fresh = await db_session.get(Run, (f.run.tenant_id, response.json()["run_id"]), populate_existing=True)
    assert fresh.run_id != f.run.run_id and fresh.state == "submitted"
    (proof,) = fresh.admission["predecessor_retirement"]
    assert proof["run_id"] == f.run.run_id and proof["run_revision"] == f.run.revision
    assert proof["native_job_ref"] == f.run.native_job_ref and proof["native_trigger_id"] == f.row.native_trigger_id
    assert proof["settled_work_ids"] == [f.work.work_id]
    assert proof["trigger"]["status"] == trigger_status
    assert proof["trigger_retirement"]["state"] == ("paused" if trigger_status == "Inactive" else "schedule_exhausted")
    assert proof["trigger_retirement"]["delivery_retries"] == "not_asserted_absent"
    assert await snapshots(db_session, *protected) == before
    child = await db_session.get(CredentialServiceDelegation, fresh.admission["delegation_id"])
    assert child.parent_delegation_id == f.parent.id != f.old_parent.id
    assert [call.kwargs["write"] for call in f.adapters.call_args_list] == [False, True]
    assert f.adapter.create_trigger.call_count == 1 and f.adapter.observe_retired_invocation.call_count == 1
    assert {call[0] for call in f.native.mock_calls} <= {"get_trigger", "list_goals", "get_backlog_task"}
    assert await db_session.scalar(select(func.count()).select_from(AssessmentResult)) == 0
    assert await db_session.scalar(select(func.count()).select_from(BudgetConfig).where(BudgetConfig.entity_type == "org")) == 0
    replay = await schedule(test_client, f)
    assert replay.status_code == 200 and replay.json() == response.json()
    assert f.adapter.create_trigger.call_count == 1 and f.adapter.observe_retired_invocation.call_count == 1


@pytest.mark.parametrize(
    "change",
    [
        "deadline",
        "active",
        "unknown",
        "scheduled",
        "pending_work",
        "leased_work",
        "dispatching_work",
        "foreign_work",
        "missing_work",
        "missing_task_pin",
        "missing_execution_pin",
        "native_identity",
        "binding_generation",
        "asset",
        "configuration_hash",
        "definition",
        "owner",
        "provider",
        "schedule",
        "next_check",
        "result",
        "invalid_polls",
    ],
)
async def test_unsettled_or_changed_predecessor_rejects_before_any_provider_preflight(test_client, db_session, expired_review, change):
    f = expired_review
    if change == "deadline":
        f.run.deadline_at = datetime.now(UTC) + timedelta(minutes=1)
    elif change in {"active", "unknown", "scheduled"}:
        f.row.state = {"active": "running", "unknown": "outcome_unknown", "scheduled": "scheduled"}[change]
    elif change == "pending_work":
        f.work.completed_at = None
    elif change == "leased_work":
        f.work.lease_owner, f.work.lease_until = "worker", datetime.now(UTC) + timedelta(minutes=1)
    elif change == "dispatching_work":
        f.work.dispatch_owner, f.work.dispatch_until = "dispatcher", datetime.now(UTC) + timedelta(seconds=20)
    elif change == "foreign_work":
        f.work.kind = "execute"
    elif change == "missing_work":
        await db_session.delete(f.work)
    elif change in {"missing_task_pin", "missing_execution_pin"}:
        setattr(f.row, "native_" + change.removeprefix("missing_").removesuffix("_pin") + "_id", None)
    elif change == "native_identity":
        f.run.native_job_ref = {**f.run.native_job_ref, "record_id": "foreign"}
    elif change == "binding_generation":
        f.run.binding_generation += 1
    elif change == "asset":
        f.run.admission = {**f.run.admission, "native_asset_ref": {"asset_id": "foreign"}}
    elif change in {"configuration_hash", "definition", "owner", "provider", "schedule"}:
        field = {"definition": "definition_hash", "owner": "actor_id", "provider": "provider_identity", "schedule": "scheduled_at"}.get(
            change, change
        )
        f.run.admission = {**f.run.admission, field: "changed"}
    elif change == "next_check":
        f.run.next_check_at = datetime.now(UTC)
    elif change == "result":
        f.row.result_id = str(uuid4())
    else:
        f.run.admission = {**f.run.admission, "limits": {**f.run.admission["limits"], "max_polls": 61}}
    await db_session.commit()
    response = await schedule(test_client, f)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "operational_review_already_active", response.text
    f.adapter.observe_retired_invocation.assert_not_called()
    f.adapter.create_trigger.assert_not_called()
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 1


@pytest.mark.parametrize("change", ["running", "unknown", "trigger", "goal", "execution", "denied"])
async def test_native_unknown_or_nonterminal_predecessor_rejects_with_no_mutation(test_client, db_session, expired_review, change):
    f = expired_review
    if change in {"running", "unknown"}:
        f.native.get_backlog_task.return_value["task"]["status"] = "IN_PROGRESS" if change == "running" else "UNKNOWN"
        f.native.get_trigger.return_value["trigger"]["status"] = "Inactive"
    elif change == "trigger":
        f.native.get_trigger.return_value["trigger"]["condition"]["schedule"]["expression"] = "rate(1 minute)"
    elif change == "goal":
        f.native.list_goals.return_value["goals"][0]["lastTaskId"] = "different"
    elif change == "execution":
        f.native.get_backlog_task.return_value["task"]["executionId"] = "different"
    else:
        f.native.get_trigger.side_effect = ClientError(
            {
                "Error": {"Code": "AccessDeniedException", "Message": "private provider error body"},
                "ResponseMetadata": {"RequestId": "aws-request-123"},
            },
            "GetTrigger",
        )
    before = await snapshots(db_session, f.run, f.row, f.old_parent, f.old_child)
    response = await schedule(test_client, f)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "operational_review_already_active", response.text
    if change == "denied":
        assert response.json()["detail"]["provider_error"] == {
            "code": "AccessDeniedException",
            "operation": "GetTrigger",
            "request_id": "aws-request-123",
        }
        assert "private provider error body" not in response.text
    else:
        assert response.json()["detail"]["reason_code"] == "operational_review_predecessor_contract_mismatch"
    f.adapter.create_trigger.assert_not_called()
    assert await snapshots(db_session, f.run, f.row, f.old_parent, f.old_child) == before


@pytest.mark.parametrize("change", ["revoked", "paused", "configuration", "binding"])
async def test_current_gates_rechecked_after_predecessor_provider_reads(test_client, db_session, expired_review, monkeypatch, change):
    from src.l5_devops_review_preflight import predecessor_proofs

    f = expired_review

    async def changed_after_read(*args):
        result = await predecessor_proofs(*args)
        if change == "revoked":
            f.parent.revoked_at = datetime.now(UTC)
        elif change == "paused":
            f.version.settings = {**f.version.settings, "devops": {**f.version.settings["devops"], "paused": True}}
        elif change == "configuration":
            f.version.settings = {**f.version.settings, "limits": {**f.version.settings["limits"], "max_cost": "4"}}
        else:
            f.binding.revision += 1
        # Make the changed authority visible in SQL, as a concurrent committed
        # owner update would be. An unflushed ORM edit is not live authority.
        await db_session.flush()
        return result

    monkeypatch.setattr("src.l5_devops_operational_reviews.predecessor_proofs", changed_after_read)
    response = await schedule(test_client, f)
    assert response.status_code in {403, 409, 412}, response.text
    f.adapter.create_trigger.assert_not_called()
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 1


async def test_revocation_after_intent_commit_prevents_native_submission_and_closes_only_new_work(
    test_client, db_session, expired_review, monkeypatch
):
    from src.l5_devops_review_preflight import recheck_authority

    f = expired_review
    before = await snapshots(db_session, f.run, f.row, f.work, f.old_parent, f.old_child)

    async def revoke_before_final_check(service, *args, **kwargs):
        if kwargs.get("lock"):
            f.parent.revoked_at = datetime.now(UTC)
            await db_session.flush()
        return await recheck_authority(service, *args, **kwargs)

    monkeypatch.setattr("src.l5_devops_operational_reviews.recheck_authority", revoke_before_final_check)
    response = await schedule(test_client, f)
    assert response.status_code == 200 and response.json()["state"] == "failed", response.text
    assert response.json()["cleanup_state"] == "not_created" and response.json()["native_trigger_id"] is None
    fresh = await db_session.get(Run, (f.run.tenant_id, response.json()["run_id"]), populate_existing=True)
    work = await db_session.scalar(select(Work).where(Work.run_id == fresh.run_id))
    assert fresh.state == "blocked" and fresh.provider_state == "not_started" and work.completed_at is not None
    f.adapter.create_trigger.assert_not_called()
    f.publisher.assert_not_called()
    assert await snapshots(db_session, f.run, f.row, f.work, f.old_parent, f.old_child) == before


async def another_predecessor(db, fixture):
    f = fixture
    # Fixture allowances leave space for one separately admitted invocation.
    f.run.admission = {**f.run.admission, "limits": {**f.run.admission["limits"], "max_cost": "1"}}
    await db.flush()
    run_data, row_data, work_data = await snapshots(db, f.run, f.row, f.work)
    identifier = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    second = Run(**{**run_data, "run_id": identifier})
    row = DevopsOperationalReviewRun(**{**row_data, "run_id": identifier})
    work = Work(**{**work_data, "work_id": str(uuid4()), "run_id": identifier})
    db.add(second)
    await db.flush()
    db.add_all([row, work])
    await db.commit()
    return second, row


@pytest.mark.parametrize("change", ["later_active", "later_mismatch", "inventory_limit"])
async def test_every_blocker_is_checked_and_inventory_is_bounded(test_client, db_session, expired_review, monkeypatch, change):
    f = expired_review
    second, row = await another_predecessor(db_session, f)
    if change == "later_active":
        second.state, row.state = "running", "running"
    elif change == "later_mismatch":
        row.native_task_id = "second-retained-task"
        second.native_job_ref = {**second.native_job_ref, "record_revision": row.native_task_id}
    else:
        monkeypatch.setattr("src.l5_devops_review_preflight.MAX_PREDECESSORS", 1)
    await db_session.commit()
    response = await schedule(test_client, f)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "operational_review_already_active", response.text
    assert f.adapter.observe_retired_invocation.call_count == {"later_active": 1, "later_mismatch": 2, "inventory_limit": 0}[change]
    f.adapter.create_trigger.assert_not_called()
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 2


async def test_work_inventory_overflow_cannot_hide_unsettled_observation(test_client, db_session, expired_review):
    f = expired_review
    (data,) = await snapshots(db_session, f.work)
    for step in range(1, 61):
        db_session.add(Work(**{**data, "work_id": str(uuid4()), "step": step}))
    await db_session.commit()
    response = await schedule(test_client, f)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "operational_review_already_active", response.text
    f.adapter.observe_retired_invocation.assert_not_called()
    f.adapter.create_trigger.assert_not_called()


async def test_two_retired_predecessors_keep_two_distinct_proofs_on_the_new_admission(test_client, db_session, expired_review):
    f = expired_review
    second, row = await another_predecessor(db_session, f)
    row.native_trigger_id, row.native_task_id, row.native_execution_id = "second-trigger", "second-task", "second-execution"
    second.native_job_ref = {**second.native_job_ref, "record_id": "second-execution", "record_revision": "second-task"}
    await db_session.commit()
    original_trigger = deepcopy(f.native.get_trigger.return_value["trigger"])
    original_task = deepcopy(f.native.get_backlog_task.return_value["task"])
    original_goal = deepcopy(f.native.list_goals.return_value["goals"][0])
    f.native.get_trigger.side_effect = lambda **args: {"trigger": {**original_trigger, "triggerId": args["triggerId"]}}
    f.native.get_backlog_task.side_effect = lambda **args: {
        "task": {
            **original_task,
            "taskId": args["taskId"],
            "executionId": "second-execution" if args["taskId"] == "second-task" else "prior-execution",
        }
    }
    f.native.list_goals.return_value = {"goals": [original_goal, {**original_goal, "goalId": "second-trigger", "lastTaskId": "second-task"}]}
    before = await snapshots(db_session, f.run, f.row, second, row, f.old_parent, f.old_child)
    response = await schedule(test_client, f)
    assert response.status_code == 200, response.text
    new = await db_session.get(Run, (f.run.tenant_id, response.json()["run_id"]), populate_existing=True)
    assert [(proof["run_id"], proof["trigger_retirement"]["native_task_id"]) for proof in new.admission["predecessor_retirement"]] == [
        (f.run.run_id, "prior-task"),
        (second.run_id, "second-task"),
    ]
    assert await snapshots(db_session, f.run, f.row, second, row, f.old_parent, f.old_child) == before
    assert f.adapter.observe_retired_invocation.call_count == 2 and f.adapter.create_trigger.call_count == 1


def test_predecessor_reader_policy_cannot_mutate_a_native_review():
    import json

    binding = SimpleNamespace(
        provider_identity={"region": "us-east-1", "account_id": "123456789012"}, native_resource_ref={"record_id": "selected-space"}
    )
    (statement,) = json.loads(native_policy(binding, datetime.now(UTC) + timedelta(minutes=10), write=False))["Statement"]
    assert {action.removeprefix("aidevops:") for action in statement["Action"]} >= {
        "GetAsset",
        "GetAssetFile",
        "GetTrigger",
        "ListGoals",
        "GetBacklogTask",
        "ListExecutions",
    }
    assert all(action.startswith(("aidevops:Get", "aidevops:List")) for action in statement["Action"])
