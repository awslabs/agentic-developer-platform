"""Real SQL dispatch, fenced collection and Results for custom SRE schedules."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.models import AssessmentResult, Configuration, ConfigurationVersion, Finding, Run, Work
from l5_services.models.base import Base
from l5_services.models.devops_operational_review import DevopsOperationalReview, DevopsOperationalReviewRun
from l5_services.adapters.devops.operational_reviews import OperationalReviewAdapter, ReviewTask
from l5_services.workers.execution import AuthorityRevoked, ExecutionService
from l5_services.workers.operational_reviews import execute_operational_review

NOW = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
SCOPE = {"tenant_id": "tenant", "product_id": "product", "project_id": "project"}
ENVELOPE = {"schema_version": "1.0", "work_id": "work", "generation": 1}


@pytest.fixture
async def fixture(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'review.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    asset = {"asset_id": "custom-agent", "version": 1}
    async with sessions() as db:
        db.add(Configuration(**SCOPE, configuration_id="config", service_id="devops", relationship_revision="1",
            owner_id="owner", current_revision=1, handoff_state="linked"))
        db.add(ConfigurationVersion(tenant_id="tenant", configuration_id="config", revision=1, settings={},
            inherited_fields=[], gaps=[], state="ready", hash="a" * 64))
        db.add(DevopsOperationalReview(**SCOPE, review_id="review", binding_id="binding", binding_generation=1,
            configuration_revision=1, name="review", definition={}, definition_hash="b" * 64, prompt="Read-only",
            native_asset_ref=asset, native_space_id="space", state="ready", created_at=NOW))
        db.add(Run(**SCOPE, run_id="run", service_id="devops", configuration_id="config", configuration_revision=1,
            binding_id="binding", binding_generation=1, trigger_id="review", state="submitted", provider_state="running",
            deadline_at=NOW + timedelta(hours=1), input={"capability": "prevention", "sources": []},
            admission={"scope": SCOPE, "review_id": "review", "native_asset_ref": asset, "definition_hash": "b" * 64,
                "causal_origin": "operational_review", "connection_ref": {"source_connection_id": "connection"},
                "provider_identity": {"account_id": "123456789012", "region": "us-east-1"}, "limits": {"max_polls": 60}}))
        db.add(DevopsOperationalReviewRun(tenant_id="tenant", run_id="run", review_id="review", request={"max_cost": "5"},
            request_hash="c" * 64, scheduled_at=NOW, native_trigger_id="trigger", state="scheduled", cleanup_state="pending"))
        db.add(Work(tenant_id="tenant", work_id="work", run_id="run", kind="operational_review", generation=1, step=0, due_at=NOW))
        await db.commit()
    task = {"agentSpaceId": "space", "taskId": "native-task", "executionId": "execution", "status": "COMPLETED"}
    adapter = Mock(asset=Mock(return_value=asset), task=Mock(return_value=ReviewTask(task, "execution")),
        retire_trigger=Mock(return_value={"state": "paused", "provider_trigger_status": "Inactive"}), collect=Mock(return_value={
        "native_trigger_id": "trigger", "task": task, "journal_records": [{"content": "report"}],
        "trigger_retirement": {"state": "paused", "provider_trigger_status": "Inactive"},
        "operational_recommendations": [{"recommendationId": "finding", "title": "Desired count below policy"}]}))
    clock = [NOW]
    service = ExecutionService(sessions, None, None, AsyncMock(), AsyncMock(return_value=Mock()),
                               clock=lambda: clock[0], service_id="devops")
    yield SimpleNamespace(service=service, sessions=sessions, adapter=adapter, clock=clock)
    await engine.dispose()


async def read(fixture):
    async with fixture.sessions() as db:
        return (await db.get(Run, ("tenant", "run")), await db.get(DevopsOperationalReviewRun, ("tenant", "run")),
                (await db.scalars(select(Work).order_by(Work.step))).all(),
                await db.scalar(select(func.count()).select_from(AssessmentResult)),
                await db.scalar(select(func.count()).select_from(Finding)))


async def test_worker_completes_one_owned_schedule_with_results_and_no_native_submission(fixture):
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, row.cleanup_state, results, findings) == ("succeeded", "completed", "paused", 1, 1)
    assert run.native_job_ref["record_id"] == "execution" and row.result_id
    assert len(work) == 1 and work[0].completed_at
    fixture.adapter.create.assert_not_called()
    fixture.adapter.create_trigger.assert_not_called()
    assert not await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    assert (await read(fixture))[3:] == (1, 1)


async def test_worker_preserves_exhaustion_proof_and_active_provider_status_without_native_pause(fixture):
    proof = {"state": "schedule_exhausted", "provider_trigger_status": "Active",
             "no_future_scheduled_occurrences": True, "delivery_retries": "not_asserted_absent",
             "native_task_id": "native-task", "native_execution_id": "execution"}
    fixture.adapter.retire_trigger.return_value = proof
    fixture.adapter.collect.return_value["trigger"] = {"status": "Active"}
    fixture.adapter.collect.return_value["trigger_retirement"] = proof
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, row.cleanup_state, results, findings) == ("succeeded", "completed", "schedule_exhausted", 1, 1)
    assert run.monitoring["operational_review_retirement"] == proof
    assert run.deadline_at.replace(tzinfo=UTC) == NOW + timedelta(hours=1)
    assert len(work) == 1 and work[0].completed_at
    async with fixture.sessions() as db:
        report = await db.get(AssessmentResult, ("tenant", row.result_id))
        assert report.payload["trigger"]["status"] == "Active"
        assert report.payload["trigger_retirement"] == proof
    fixture.adapter.pause_trigger.assert_not_called()
    fixture.adapter.create_trigger.assert_not_called()


@pytest.mark.parametrize(("initial", "final"), [("paused", "schedule_exhausted"), ("schedule_exhausted", "paused")])
async def test_worker_state_matches_final_collected_retirement_when_provider_status_changes(fixture, initial, final):
    def proof(state):
        return {"state": state, "provider_trigger_status": "Inactive" if state == "paused" else "Active",
                "no_future_scheduled_occurrences": True, "delivery_retries": "not_asserted_absent"}
    fixture.adapter.retire_trigger.return_value = proof(initial)
    fixture.adapter.collect.return_value["trigger_retirement"] = proof(final)
    fixture.adapter.collect.return_value["trigger"] = {"status": proof(final)["provider_trigger_status"]}
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, _, results, findings = await read(fixture)
    assert (run.state, row.cleanup_state, results, findings) == ("succeeded", final, 1, 1)
    assert run.monitoring["operational_review_retirement"] == proof(final)
    async with fixture.sessions() as db:
        report = await db.get(AssessmentResult, ("tenant", row.result_id))
        assert report.payload["trigger_retirement"] == proof(final)
        assert report.payload["trigger"]["status"] == proof(final)["provider_trigger_status"]


async def test_exhausted_schedule_does_not_extend_deadline_or_authorize_collection(fixture):
    async with fixture.sessions() as db:
        row = await db.get(DevopsOperationalReviewRun, ("tenant", "run"))
        row.cleanup_state, row.state = "schedule_exhausted", "collecting"
        run = await db.get(Run, ("tenant", "run"))
        run.state, run.provider_state = "collecting", "completed"
        await db.commit()
    fixture.clock[0] += timedelta(hours=1)
    factory = Mock(return_value=fixture.adapter)
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=factory)
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, row.cleanup_state, results, findings) == ("expired", "observation_expired", "schedule_exhausted", 0, 0)
    assert row.last_error["code"] == "operational_review_observation_expired"
    assert len(work) == 1 and work[0].completed_at
    factory.assert_not_called()
    fixture.service.authorize.assert_not_called()


async def test_collection_failure_stays_collecting_and_successor_collects_same_run(fixture):
    fixture.adapter.collect.side_effect = TimeoutError("report not ready")
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, results, findings) == ("collecting", "collecting", 0, 0)
    assert row.native_task_id == "native-task" and row.last_error
    assert len(work) == 2 and work[-1].kind == "operational_review"
    fixture.adapter.collect.side_effect = None
    fixture.clock[0] += timedelta(seconds=60)
    assert await execute_operational_review(fixture.service, {**ENVELOPE, "work_id": work[-1].work_id},
                                            adapter_factory=Mock(return_value=fixture.adapter))
    assert (await read(fixture))[0].state == "succeeded"
    assert fixture.adapter.retire_trigger.call_count == 1
    fixture.adapter.create_trigger.assert_not_called()


async def test_broker_timeout_preserves_original_review_and_retries_only_observation(fixture):
    fixture.adapter.asset.side_effect = TimeoutError("broker proof unavailable")
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, row.cleanup_state) == ("submitted", "scheduled", "pending")
    assert row.native_trigger_id == "trigger" and row.native_task_id is None
    assert results == findings == 0 and len(work) == 2
    assert row.last_error["code"] == "operational_review_readback_unverified"
    assert work[-1].kind == "operational_review" and work[-1].due_at.replace(tzinfo=UTC) == NOW + timedelta(seconds=60)
    fixture.adapter.task.assert_not_called()
    fixture.adapter.pause_trigger.assert_not_called()

    fixture.adapter.asset.side_effect = None
    fixture.clock[0] += timedelta(seconds=60)
    assert await execute_operational_review(fixture.service, {**ENVELOPE, "work_id": work[-1].work_id},
                                            adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, row.cleanup_state, results, findings) == ("succeeded", "completed", "paused", 1, 1)
    assert row.native_trigger_id == "trigger" and row.native_task_id == "native-task"
    fixture.adapter.create.assert_not_called()
    fixture.adapter.create_trigger.assert_not_called()


@pytest.mark.parametrize("elapsed", [-60, 0, 600, 1799, 1800, 1801])
async def test_missing_task_observes_flexible_window_without_cancellation_or_replay(fixture, elapsed):
    fixture.clock[0] = NOW + timedelta(seconds=max(0, elapsed))
    scheduled_at = fixture.clock[0] - timedelta(seconds=elapsed)
    async with fixture.sessions() as db:
        row = await db.get(DevopsOperationalReviewRun, ("tenant", "run"))
        row.scheduled_at = scheduled_at
        row.last_error = {"code": "operational_review_readback_unverified", "message": ""}
        await db.commit()
    fixture.adapter.task.return_value = None
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, row.cleanup_state, results, findings) == ("submitted", "scheduled", "pending", 0, 0)
    assert row.native_trigger_id == "trigger" and row.native_task_id is None and row.native_execution_id is None
    assert run.deadline_at.replace(tzinfo=UTC) == NOW + timedelta(hours=1)
    assert run.admission["limits"] == {"max_polls": 60}
    assert row.last_error is None if elapsed < 1800 else row.last_error["code"] == "native_task_linkage_unverified"
    assert run.monitoring["operational_review_delivery"]["delivery_window_ends_at"] == (scheduled_at + timedelta(minutes=30)).isoformat()
    assert len(work) == 2 and work[0].completed_at and work[1].step == 1
    fixture.adapter.pause_trigger.assert_not_called()
    fixture.adapter.retire_trigger.assert_not_called()
    fixture.adapter.create_trigger.assert_not_called()
    fixture.adapter.collect.assert_not_called()


@pytest.mark.parametrize(("status", "outcome"), [("COMPLETED", "completed"), ("FAILED", "failed"),
                                                ("TIMED_OUT", "failed"), ("CANCELED", "stopped")])
async def test_terminal_task_waits_for_window_retirement_then_finishes_same_run(fixture, status, outcome):
    fixture.adapter.task.return_value.native["status"] = status
    fixture.adapter.retire_trigger.return_value = {"state": "pending", "provider_trigger_status": "Active",
        "delivery_window_ends_at": (NOW + timedelta(minutes=30)).isoformat()}
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, run.provider_state, row.cleanup_state) == ("collecting", "collecting", outcome, "pending")
    assert row.native_task_id == "native-task" and row.native_execution_id == "execution"
    assert results == findings == 0 and len(work) == 2
    fixture.adapter.collect.assert_not_called()
    fixture.adapter.pause_trigger.assert_not_called()
    fixture.clock[0] = NOW + timedelta(minutes=30)
    proof = {"state": "schedule_exhausted", "provider_trigger_status": "Active"}
    fixture.adapter.retire_trigger.return_value = proof
    fixture.adapter.collect.return_value["trigger_retirement"] = proof
    assert await execute_operational_review(fixture.service, {**ENVELOPE, "work_id": work[-1].work_id},
                                            adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert row.cleanup_state == "schedule_exhausted"
    assert run.state == ("succeeded" if outcome == "completed" else "cancelled" if outcome == "stopped" else outcome)
    assert row.state == outcome and len(work) == 2 and all(w.completed_at for w in work)
    assert results == findings == (1 if outcome == "completed" else 0)
    assert run.deadline_at.replace(tzinfo=UTC) == NOW + timedelta(hours=1)
    fixture.adapter.pause_trigger.assert_not_called()
    fixture.adapter.create_trigger.assert_not_called()


@pytest.mark.parametrize("task_has_execution", [True, False])
async def test_delayed_native_report_keeps_same_task_collecting_then_registers_real_zero_findings(fixture, task_has_execution):
    native = Mock()
    native.list_journal_records.return_value = {"records": []}
    native.list_recommendations.return_value = {"recommendations": []}
    fixture.adapter.task.return_value.native["taskType"] = "CUSTOM"
    space_arn = "arn:aws:aidevops:us-east-1:123456789012:agentspace/space"
    goal = {"goalId": "trigger", "agentSpaceArn": space_arn, "goalType": "CUSTOMER_DEFINED", "lastTaskId": "native-task"}
    observed = fixture.adapter.task.return_value
    fixture.adapter.task.return_value = ReviewTask(observed.native, observed.execution_id, trigger_goal=goal)
    if not task_has_execution:
        task = fixture.adapter.task.return_value.native
        task.pop("executionId")
        fixture.adapter.task.return_value = ReviewTask(task, "execution", {
            "agent_space_id": "space", "task_id": "native-task", "pages": [{"executions": [
                {"agentSpaceId": "space", "executionId": "execution", "agentSubTask": "OperationalReview"}]}]}, goal)
    collector = OperationalReviewAdapter(native, "space", space_arn=space_arn, clock=lambda: fixture.clock[0])
    collector.trigger = Mock(return_value={"triggerId": "trigger", "status": "Inactive",
                                          "action": {"actionType": "create:task", "task": {"agent": "custom:custom-agent"}}})
    native.list_goals.return_value = {"goals": [goal]}
    native.get_backlog_task.return_value = {"task": fixture.adapter.task.return_value.native}
    if not task_has_execution:
        native.list_executions.return_value = fixture.adapter.task.return_value.execution_lookup["pages"][0]
    fixture.adapter.collect.side_effect = collector.collect
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, row.cleanup_state, results, findings) == ("collecting", "collecting", "paused", 0, 0)
    assert row.native_task_id == "native-task" and row.native_execution_id == "execution" and row.result_id is None
    assert "output is not available yet" in row.last_error["message"]
    assert len(work) == 2 and work[-1].due_at.replace(tzinfo=UTC) == NOW + timedelta(seconds=60)
    native.list_journal_records.return_value = {"records": [{"agentSpaceId": "space", "executionId": "execution",
        "content": {"text": "AV-1 passed: desiredCount is 2. No policy deviations."}}]}
    fixture.clock[0] += timedelta(seconds=60)
    assert await execute_operational_review(fixture.service, {**ENVELOPE, "work_id": work[-1].work_id},
                                            adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, row.cleanup_state, results, findings) == ("succeeded", "completed", "paused", 1, 0)
    assert row.native_task_id == "native-task" and row.native_execution_id == "execution"
    async with fixture.sessions() as db:
        report = await db.get(AssessmentResult, ("tenant", row.result_id))
        assert ("executionId" in report.payload["task"]) is task_has_execution
        assert report.payload["native_execution_id"] == "execution"
        if not task_has_execution:
            assert report.payload["execution_lookup"]["task_id"] == "native-task"
    assert fixture.adapter.retire_trigger.call_count == 1
    fixture.adapter.create.assert_not_called()
    fixture.adapter.create_trigger.assert_not_called()


async def test_unknown_trigger_reconciles_without_replaying_create(fixture):
    async with fixture.sessions() as db:
        row = await db.get(DevopsOperationalReviewRun, ("tenant", "run"))
        row.native_trigger_id, row.state = None, "outcome_unknown"
        await db.commit()
    fixture.adapter.reconcile_trigger.return_value = None
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    _, row, work, results, _ = await read(fixture)
    assert row.last_error["code"] == "native_trigger_outcome_unknown" and not results and len(work) == 2
    fixture.adapter.create_trigger.assert_not_called()
    fixture.adapter.task.assert_not_called()


@pytest.mark.parametrize("reason", ["revoked", "expired"])
async def test_closed_authority_prevents_native_effects_and_stops_background_work(fixture, reason):
    if reason == "revoked":
        fixture.service.authorize.side_effect = AuthorityRevoked("revoked")
    else:
        fixture.clock[0] += timedelta(hours=2)
    factory = Mock(return_value=fixture.adapter)
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=factory)
    run, row, work, results, _ = await read(fixture)
    assert run.state == ("blocked" if reason == "revoked" else "expired")
    assert len(work) == 1 and row.cleanup_state == "pending" and not results
    factory.assert_not_called()


async def test_expired_worker_lease_cannot_publish_success(fixture):
    def delayed(*args):
        fixture.clock[0] += timedelta(minutes=6)
        return fixture.adapter.collect.return_value
    fixture.adapter.collect.side_effect = delayed
    assert not await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=Mock(return_value=fixture.adapter))
    run, row, work, results, findings = await read(fixture)
    assert (run.state, row.state, results, findings) == ("submitted", "scheduled", 0, 0)
    assert not work[0].completed_at


async def test_original_poll_allowance_stops_observation_without_restarting_native_work(fixture):
    async with fixture.sessions() as db:
        work = await db.get(Work, ("tenant", "work"))
        work.step = 60
        await db.commit()
    factory = Mock(return_value=fixture.adapter)
    assert await execute_operational_review(fixture.service, ENVELOPE, adapter_factory=factory)
    run, row, work, results, _ = await read(fixture)
    assert (run.state, row.state, row.last_error["code"]) == ("expired", "observation_expired", "operational_review_poll_limit")
    assert len(work) == 1 and results == 0
    fixture.service.authorize.assert_not_called()
    factory.assert_not_called()
