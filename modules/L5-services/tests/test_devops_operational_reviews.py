"""Custom reviews use real Asset/Trigger contracts, scoped reads and one-shot schedules."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
from botocore.stub import Stubber
import pytest

from l5_services.adapters.devops.operational_reviews import OperationalReviewAdapter, ReviewContractError, ReviewTask, pages
from l5_services.devops.operational_reviews import (
    OperationalReviewDefinition, canonical_digest, delivery_window_end, review_prompt, scheduled_expression, validate_resources, validate_settings,
)

NOW = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)
RESOURCE = "arn:aws:ecs:us-east-1:123456789012:service/demo/demo"
SPACE = "9a834999-aabe-42d8-9d7f-4f48e6261e77"
SPACE_ARN = "arn:aws:aidevops:us-east-1:123456789012:agentspace/" + SPACE


def review():
    definition = {"configuration_revision": 3, "name": "demo-operational-review",
                  "policy_markdown": "POL-1: The selected ECS service must retain at least one running task.",
                  "resource_arns": [RESOURCE], "tools": ["ecs:DescribeServices"]}
    identifier = "3372fb32-88dc-496d-a75f-9f41596517bc"
    prompt = review_prompt(definition, {"product_id": "demo", "project_id": "project"}, identifier)
    row = SimpleNamespace(review_id=identifier, name=definition["name"], definition=definition,
                          definition_hash=canonical_digest(definition), prompt=prompt, native_asset_ref=None)
    row.native_asset_ref = {"asset_id": "ki-custom-agent", "version": 1,
                            "definition_hash": row.definition_hash, "prompt_sha256": canonical_digest(prompt)}
    return row


def schedule():
    return SimpleNamespace(run_id="dda535d4-5b24-4d8c-9516-392ec9b18e02", scheduled_at=NOW + timedelta(minutes=5),
                           native_trigger_id="trigger-one", native_task_id=None, native_execution_id=None)


def goal(task_id="task"):
    return {"goalId": "trigger-one", "agentSpaceArn": SPACE_ARN,
            "goalType": "CUSTOMER_DEFINED", "lastTaskId": task_id}


def collection_adapter(client):
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN)
    adapter.trigger = Mock(return_value={"triggerId": "trigger-one", "status": "Inactive",
                                        "action": adapter.action(review())})
    client.list_goals.return_value = {"goals": [goal()]}
    client.get_backlog_task.return_value = {"task": {"agentSpaceId": SPACE, "taskId": "task",
        "executionId": "execution", "status": "COMPLETED", "taskType": "CUSTOM"}}
    return adapter


def test_dated_cron_cannot_repeat_or_cross_utc_by_accident():
    assert scheduled_expression(NOW + timedelta(minutes=5), NOW) == "cron(5 21 29 11 ? 2026)"
    for value in (NOW, NOW + timedelta(seconds=121), NOW + timedelta(days=2)):
        with pytest.raises(ValueError):
            scheduled_expression(value, NOW)


def test_mutating_tools_and_foreign_resources_are_rejected():
    definition = review().definition
    for unapproved in ("ecs:UpdateService", "use_aws", "use_kubectl"):
        with pytest.raises(ValueError):
            OperationalReviewDefinition.model_validate({**definition, "tools": [unapproved]})
    identity = {"account_id": "123456789012", "region": "us-east-1"}
    validate_resources(definition, identity, [RESOURCE])
    with pytest.raises(ValueError):
        validate_resources(definition, identity, [])
    with pytest.raises(ValueError):
        validate_resources(definition, {**identity, "account_id": "111122223333"}, [RESOURCE])


def test_additive_settings_preserve_original_investigation_validator_input():
    base = {"capabilities": ["investigation", "prevention"], "devops": {
        "operational_review": {"mode": "read_only", "schedule_mode": "bounded_once"},
        "accounts": [{"account_id": "123456789012"}], "prevention_enabled": False}}
    projected = validate_settings(base)
    assert projected == {"capabilities": ["investigation"], "devops": {
        "accounts": [{"account_id": "123456789012"}], "prevention_enabled": False}}
    assert "operational_review" in base["devops"]
    for change in ({"prevention_enabled": True}, {"operational_review": {"mode": "read_only", "schedule_mode": "recurring"}}):
        with pytest.raises(ValueError):
            validate_settings({**base, "devops": {**base["devops"], **change}})
    with pytest.raises(ValueError, match="exactly once"):
        validate_settings({**base, "capabilities": ["investigation", "prevention", "prevention"]})


def test_native_create_uses_documented_asset_shape_and_verifies_prompt():
    selected = review()
    client = boto3.client("devops-agent", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN, clock=lambda: NOW)
    metadata = {"name": selected.name, "tools": ["use_aws"], "skills": [], "memory_stores": []}
    assert "- ecs:DescribeServices" in selected.prompt and RESOURCE in selected.prompt
    assert "directly referenced ECS task definitions" not in selected.prompt
    asset = {"assetId": selected.native_asset_ref["asset_id"], "assetType": "custom_agent", "metadata": metadata,
             "version": 1, "createdAt": NOW, "updatedAt": NOW}
    stub = Stubber(client)
    # Model shapes remain checked even though the fixture supplies only the ID.
    space = {"agentSpaceId": SPACE, "name": "test-space", "createdAt": NOW, "updatedAt": NOW}
    stub.add_response("get_agent_space", {"agentSpace": space}, {"agentSpaceId": SPACE})
    stub.add_response("create_asset", {"asset": asset}, {"agentSpaceId": SPACE, "assetType": "custom_agent",
        "metadata": metadata, "content": {"file": {"path": "AGENT.md", "body": {"text": selected.prompt}}},
        "clientToken": selected.review_id})
    stub.add_response("get_agent_space", {"agentSpace": space}, {"agentSpaceId": SPACE})
    stub.add_response("get_asset", {"asset": asset}, {"agentSpaceId": SPACE, "assetId": asset["assetId"]})
    stub.add_response("get_asset_file", {"file": {"path": "AGENT.md", "content": {"text": selected.prompt}, "version": 1,
                                                  "createdAt": NOW, "updatedAt": NOW}},
        {"agentSpaceId": SPACE, "assetId": asset["assetId"], "assetVersion": 1, "path": "AGENT.md"})
    with stub:
        assert adapter.create(selected) == selected.native_asset_ref
        stub.assert_no_pending_responses()


def test_accepted_asset_does_not_allow_changed_tools_or_prompt():
    selected, client = review(), Mock()
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN)
    client.get_agent_space.return_value = {"agentSpace": {"agentSpaceId": SPACE}}
    client.get_asset.return_value = {"asset": {"assetId": "ki-custom-agent", "assetType": "custom_agent", "version": 1,
                                              "metadata": adapter.metadata(selected)}}
    client.get_asset_file.return_value = {"file": {"path": "AGENT.md", "content": {"text": "altered prompt"}}}
    with pytest.raises(ReviewContractError, match="prompt"):
        adapter.asset(selected)
    for wrong_tools in (["ecs:DescribeServices"], ["use_aws", "use_kubectl"]):
        client.get_asset.return_value["asset"]["metadata"]["tools"] = wrong_tools
        with pytest.raises(ReviewContractError, match="definition"):
            adapter.asset(selected)
    client.create_trigger.assert_not_called()


def test_native_trigger_uses_single_dated_expression_and_exact_asset():
    selected, scheduled, client = review(), schedule(), Mock()
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN, clock=lambda: NOW)
    adapter.asset = Mock(return_value=selected.native_asset_ref)
    trigger = {"triggerId": "trigger-one", "agentSpaceId": SPACE, "type": "TIME_BASED",
               "condition": {"schedule": {"expression": "cron(5 21 29 11 ? 2026)"}},
               "action": adapter.action(selected), "status": "Active"}
    client.create_trigger.return_value = {"trigger": trigger}
    client.get_trigger.return_value = {"trigger": trigger}
    assert adapter.create_trigger(selected, scheduled) == "trigger-one"
    client.create_trigger.assert_called_once_with(agentSpaceId=SPACE, type="TIME_BASED",
        condition=trigger["condition"], action=trigger["action"], status="Active", clientToken=scheduled.run_id)


def test_nearby_or_same_title_task_is_not_adopted_without_native_linkage():
    selected, scheduled = review(), schedule()
    task = {"title": selected.name, "createdAt": NOW, "taskId": "task", "taskType": "CUSTOM", "agentSpaceId": SPACE,
            "metadata": {"agent": "custom:ki-custom-agent", "triggerId": scheduled.native_trigger_id}}
    adapter = OperationalReviewAdapter(Mock(), SPACE, space_arn=SPACE_ARN)
    assert not adapter.linked_task(task, scheduled, None)
    assert not adapter.linked_task(task, scheduled, {**goal(), "goalId": "foreign"})
    assert not adapter.linked_task(task, scheduled, goal("other-task"))
    task.pop("metadata")
    assert adapter.linked_task(task, scheduled, goal())


def test_retirement_never_pauses_another_trigger_or_unbounded_schedule():
    selected, scheduled, client = review(), schedule(), Mock()
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN, clock=lambda: NOW)
    client.get_trigger.return_value = {"trigger": {"triggerId": scheduled.native_trigger_id, "agentSpaceId": SPACE,
        "type": "TIME_BASED", "condition": {"schedule": {"expression": "rate(1 minute)"}},
        "action": adapter.action(selected), "status": "Active"}}
    with pytest.raises(ReviewContractError):
        adapter.pause_trigger(selected, scheduled)
    client.update_trigger.assert_not_called()


def retirement_fixture():
    selected, scheduled, client = review(), schedule(), Mock()
    scheduled.scheduled_at = NOW
    scheduled.native_task_id, scheduled.native_execution_id = "task", "execution"
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN, clock=lambda: NOW + timedelta(minutes=30))
    client.get_trigger.return_value = {"trigger": {"triggerId": "trigger-one", "agentSpaceId": SPACE,
        "type": "TIME_BASED", "condition": {"schedule": {"expression": "cron(0 21 29 11 ? 2026)"}},
        "action": adapter.action(selected), "status": "Active"}}
    task = {"agentSpaceId": SPACE, "taskId": "task", "executionId": "execution", "status": "COMPLETED", "taskType": "CUSTOM"}
    client.list_goals.return_value = {"goals": [goal()]}
    client.get_backlog_task.return_value = {"task": task}
    client.list_journal_records.return_value = {"records": [{"agentSpaceId": SPACE, "executionId": "execution",
        "content": {"text": "AV-1 failed: desiredCount=1."}}]}
    client.list_recommendations.return_value = {"recommendations": []}
    return selected, scheduled, client, adapter, ReviewTask(task, "execution", trigger_goal=goal())


def test_exhausted_exact_dated_occurrence_retains_active_native_status_without_writes():
    selected, scheduled, client, adapter, observed = retirement_fixture()
    proof = adapter.retire_trigger(selected, scheduled, observed)
    assert proof["state"] == "schedule_exhausted" and proof["provider_trigger_status"] == "Active"
    assert proof["no_future_scheduled_occurrences"] is True
    assert proof["delivery_retries"] == "not_asserted_absent"
    assert proof["delivery_window_ends_at"] == (NOW + timedelta(minutes=30)).isoformat()
    assert proof["maximum_flexible_window_seconds"] == 1800
    assert proof["scheduled_minute_ended_at"] == (NOW + timedelta(minutes=1)).isoformat()
    result = adapter.collect(selected, scheduled, observed)
    assert result["trigger"]["status"] == "Active" and result["trigger_retirement"] == proof
    assert result["task"]["taskId"] == "task" and result["native_execution_id"] == "execution"
    for method in ("create_trigger", "update_trigger", "delete_trigger", "create_backlog_task", "update_backlog_task"):
        getattr(client, method).assert_not_called()


@pytest.mark.parametrize("status", ["Active", "Inactive"])
@pytest.mark.parametrize("outcome", ["COMPLETED", "FAILED", "TIMED_OUT", "CANCELED"])
def test_predecessor_preflight_is_read_only_and_requires_pinned_terminal_work(status, outcome):
    selected, scheduled, client, adapter, observed = retirement_fixture()
    adapter.asset = Mock(return_value=selected.native_asset_ref)
    client.get_trigger.return_value["trigger"]["status"] = status
    client.get_trigger.return_value["trigger"]["createdAt"] = NOW
    observed.native["status"] = outcome
    proof = adapter.observe_retired_invocation(selected, scheduled)
    assert proof["trigger_retirement"]["state"] == ("paused" if status == "Inactive" else "schedule_exhausted")
    assert proof["trigger_retirement"]["native_task_status"] == outcome
    assert proof["trigger_retirement"]["delivery_retries"] == "not_asserted_absent"
    assert proof["trigger"]["createdAt"] == NOW.isoformat().replace("+00:00", "Z")
    assert {call[0] for call in client.mock_calls} <= {"get_trigger", "list_goals", "get_backlog_task"}
    assert (scheduled.native_task_id, scheduled.native_execution_id) == ("task", "execution")


@pytest.mark.parametrize("fault", ["task_pin", "execution_pin", "trigger_pin", "running_inactive", "unknown", "future",
                                   "wrong_task", "wrong_execution", "goal", "asset", "repeated_cursor", "goal_during_read"])
def test_predecessor_preflight_rejects_unknown_or_changed_native_scope_without_retiring(fault):
    selected, scheduled, client, adapter, observed = retirement_fixture()
    adapter.asset = Mock(return_value=selected.native_asset_ref)
    if fault.endswith("_pin"):
        setattr(scheduled, "native_" + fault.removesuffix("_pin") + "_id", None)
    elif fault == "running_inactive":
        client.get_trigger.return_value["trigger"]["status"] = "Inactive"
        observed.native["status"] = "IN_PROGRESS"
    elif fault == "unknown":
        observed.native["status"] = "UNKNOWN"
    elif fault == "future":
        adapter.clock = lambda: NOW - timedelta(minutes=1)
    elif fault == "wrong_task":
        observed.native["taskId"] = "different"
    elif fault == "wrong_execution":
        observed.native["executionId"] = "different"
    elif fault == "goal":
        client.list_goals.return_value = {"goals": [goal("different")]}
    elif fault == "asset":
        adapter.asset.return_value = {**selected.native_asset_ref, "version": 2}
    elif fault == "repeated_cursor":
        client.list_goals.return_value = {"goals": [], "nextToken": "again"}
    elif fault == "goal_during_read":
        client.list_goals.side_effect = [{"goals": [goal()]}, {"goals": [goal("different")]}]
    with pytest.raises(ReviewContractError):
        adapter.observe_retired_invocation(selected, scheduled)
    for method in ("create_asset", "create_trigger", "update_trigger", "delete_trigger", "create_backlog_task"):
        getattr(client, method).assert_not_called()


@pytest.mark.parametrize("fault", ["second59", "minute10", "window_last_second", "future", "running", "missing_status", "missing_task_pin", "missing_execution_pin"])
def test_exhaustion_needs_elapsed_delivery_window_and_terminal_task(fault):
    selected, scheduled, client, adapter, observed = retirement_fixture()
    if fault == "second59":
        adapter.clock = lambda: NOW + timedelta(seconds=59)
    elif fault == "minute10":
        adapter.clock = lambda: NOW + timedelta(minutes=10)
    elif fault == "window_last_second":
        adapter.clock = lambda: NOW + timedelta(minutes=30) - timedelta(seconds=1)
    elif fault == "future":
        adapter.clock = lambda: NOW - timedelta(minutes=1)
    elif fault == "running":
        observed.native["status"] = "IN_PROGRESS"
    elif fault == "missing_status":
        observed.native.pop("status")
    elif fault == "missing_task_pin":
        scheduled.native_task_id = None
    else:
        scheduled.native_execution_id = None
    assert adapter.retirement_proof(scheduled, observed, client.get_trigger.return_value["trigger"], goal()) is None
    with pytest.raises(ReviewContractError, match="future scheduled|has not completed"):
        adapter.collect(selected, scheduled, observed)
    client.update_trigger.assert_not_called()


@pytest.mark.parametrize("fault", ["wildcard_year", "other_date", "extra_spec", "action", "space", "goal", "task", "execution"])
def test_exhaustion_cannot_accept_drifted_trigger_or_native_work(fault):
    selected, scheduled, client, adapter, observed = retirement_fixture()
    trigger = client.get_trigger.return_value["trigger"]
    if fault == "wildcard_year":
        trigger["condition"]["schedule"]["expression"] = "cron(0 21 29 11 ? *)"
    elif fault == "other_date":
        trigger["condition"]["schedule"]["expression"] = "cron(0 21 30 11 ? 2026)"
    elif fault == "extra_spec":
        trigger["condition"]["schedule"]["spec"] = {"cron": {"expression": "rate(1 minute)"}}
    elif fault == "action":
        trigger["action"] = {"actionType": "create:task", "task": {"agent": "custom:foreign"}}
    elif fault == "space":
        trigger["agentSpaceId"] = "foreign"
    elif fault == "goal":
        client.list_goals.return_value = {"goals": [goal("other-task")]}
    elif fault == "task":
        scheduled.native_task_id = "original-other-task"
    else:
        scheduled.native_execution_id = "original-other-execution"
    with pytest.raises(ReviewContractError):
        adapter.retire_trigger(selected, scheduled, observed)
    client.update_trigger.assert_not_called()
    client.delete_trigger.assert_not_called()


@pytest.mark.parametrize("fault", ["goal", "task", "execution", "status"])
def test_collect_rechecks_native_work_after_report_reads_before_accepting_exhaustion(fault):
    selected, scheduled, client, adapter, observed = retirement_fixture()
    def output(**kwargs):
        if fault == "goal":
            client.list_goals.return_value = {"goals": [goal("changed")]}
        else:
            task = dict(observed.native)
            task[{"task": "taskId", "execution": "executionId", "status": "status"}[fault]] = "changed"
            client.get_backlog_task.return_value = {"task": task}
        return {"records": [{"agentSpaceId": SPACE, "executionId": "execution", "content": "real report"}]}
    client.list_journal_records.side_effect = output
    with pytest.raises(ReviewContractError):
        adapter.collect(selected, scheduled, observed)
    client.update_trigger.assert_not_called()


@pytest.mark.parametrize("code", ["ValidationException", "AccessDeniedException"])
def test_retirement_never_relabels_unrelated_native_errors_as_exhaustion(code):
    from botocore.exceptions import ClientError
    selected, scheduled, client, adapter, observed = retirement_fixture()
    adapter.clock = lambda: NOW + timedelta(seconds=59)
    client.get_trigger.side_effect = ClientError({"Error": {"Code": code, "Message": "different failure"}}, "GetTrigger")
    with pytest.raises(ClientError) as caught:
        adapter.retire_trigger(selected, scheduled, observed)
    assert caught.value.response["Error"]["Code"] == code
    client.update_trigger.assert_not_called()


@pytest.mark.parametrize("seconds", [-1, 0, 60, 600, 1799])
def test_terminal_task_inside_delivery_window_waits_without_cancelling_native_trigger(seconds):
    selected, scheduled, client, adapter, observed = retirement_fixture()
    adapter.clock = lambda: NOW + timedelta(seconds=seconds)
    proof = adapter.retire_trigger(selected, scheduled, observed)
    assert proof["state"] == "pending" and proof["provider_trigger_status"] == "Active"
    assert proof["no_future_scheduled_occurrences"] is False
    assert proof["delivery_window_ends_at"] == delivery_window_end(NOW).isoformat()
    assert proof["delivery_retries"] == "not_asserted_absent"
    client.update_trigger.assert_not_called()
    client.create_trigger.assert_not_called()


@pytest.mark.parametrize("seconds", [1800, 1801, 3600])
def test_elapsed_flexible_window_does_not_retire_a_still_running_task(seconds):
    selected, scheduled, client, adapter, observed = retirement_fixture()
    adapter.clock = lambda: NOW + timedelta(seconds=seconds)
    observed.native["status"] = "IN_PROGRESS"
    assert adapter.retire_trigger(selected, scheduled, observed)["state"] == "pending"
    client.update_trigger.assert_not_called()


def test_delivery_window_normalizes_sql_and_offset_times_to_utc():
    assert delivery_window_end(NOW.replace(tzinfo=None)) == NOW + timedelta(minutes=30)
    assert delivery_window_end(datetime.fromisoformat("2026-11-29T23:00:00+02:00")) == NOW + timedelta(minutes=30)


def test_reconciliation_does_not_replay_asset_or_trigger_creation():
    selected, scheduled, client = review(), schedule(), Mock()
    client.list_assets.return_value = {"items": []}
    client.list_triggers.return_value = {"items": []}
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN, clock=lambda: NOW)
    assert adapter.reconcile(selected) is None
    assert adapter.reconcile_trigger(selected, scheduled) is None
    client.create_asset.assert_not_called()
    client.create_trigger.assert_not_called()


def test_pagination_cannot_loop_or_hide_duplicate_native_selection():
    method = Mock(return_value={"items": [], "nextToken": "same"})
    with pytest.raises(ReviewContractError, match="cursor"):
        pages(method, "items", agentSpaceId=SPACE)


@pytest.mark.parametrize("content", [None, "", "  ", {}, [], {"text": " "}, {"complete": True}, {"parts": [None, {}]}])
def test_completed_native_task_cannot_finalize_before_output_is_available(content):
    selected, scheduled, client = review(), schedule(), Mock()
    task = {"agentSpaceId": SPACE, "taskId": "task", "executionId": "execution", "status": "COMPLETED",
            "taskType": "CUSTOM"}
    client.list_journal_records.return_value = {"records": [] if content is None else [
        {"agentSpaceId": SPACE, "executionId": "execution", "content": content}]}
    client.list_recommendations.return_value = {"recommendations": []}
    with pytest.raises(ReviewContractError, match="output is not available yet"):
        collection_adapter(client).collect(selected, scheduled, ReviewTask(task, "execution", trigger_goal=goal()))


@pytest.mark.parametrize("source", ["journal", "recommendation"])
def test_completed_review_retains_real_output_with_zero_or_positive_findings(source):
    selected, scheduled, client = review(), schedule(), Mock()
    task = {"agentSpaceId": SPACE, "taskId": "task", "executionId": "execution", "status": "COMPLETED",
            "taskType": "CUSTOM"}
    client.list_journal_records.return_value = {"records": [] if source != "journal" else [
        {"agentSpaceId": SPACE, "executionId": "execution", "content": {"text": "AV-1 passed: desiredCount is 2; no deviations."}}]}
    recommendation = {"recommendationId": "finding", "version": 1, "taskId": "task", "title": "Increase desired count"}
    client.list_recommendations.return_value = {"recommendations": [recommendation] if source == "recommendation" else []}
    client.get_recommendation.return_value = {"recommendation": recommendation}
    result = collection_adapter(client).collect(selected, scheduled, ReviewTask(task, "execution", trigger_goal=goal()))
    assert len(result["operational_recommendations"]) == (1 if source == "recommendation" else 0)
    assert result["journal_records"] == client.list_journal_records.return_value["records"]
    assert result["trigger_goal"] == goal()


def native_task_fixture(*, execution=True):
    selected, scheduled, client = review(), schedule(), Mock()
    task = {"agentSpaceId": SPACE, "taskId": "task", "status": "COMPLETED",
            "taskType": "CUSTOM"}
    if execution:
        task["executionId"] = "execution"
    client.list_goals.return_value = {"goals": [goal()]}
    client.get_backlog_task.return_value = {"task": task}
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN, clock=lambda: NOW)
    adapter.trigger = Mock(return_value={"triggerId": "trigger-one", "status": "Inactive",
                                        "action": adapter.action(selected)})
    return selected, scheduled, client, task, adapter


@pytest.mark.parametrize("execution", [True, False])
def test_native_task_retains_provider_payload_and_resolves_optional_execution_from_exact_lookup(execution):
    selected, scheduled, client, task, adapter = native_task_fixture(execution=execution)
    client.list_executions.side_effect = [
        {"executions": [], "nextToken": "second-page"},
        {"executions": [{"agentSpaceId": SPACE, "executionId": "execution", "agentSubTask": "OperationalReview"}]},
    ] * 2
    observed = adapter.task(selected, scheduled)
    assert observed.native == task and observed.execution_id == "execution"
    assert observed.trigger_goal == goal()
    client.list_backlog_tasks.assert_not_called()
    client.get_backlog_task.assert_called_once_with(agentSpaceId=SPACE, taskId="task")
    if execution:
        client.list_executions.assert_not_called()
    else:
        assert "executionId" not in observed.native
        assert client.list_executions.call_args_list[0].kwargs == {"agentSpaceId": SPACE, "taskId": "task", "limit": 100}
        assert client.list_executions.call_args_list[1].kwargs == {
            "agentSpaceId": SPACE, "taskId": "task", "limit": 100, "nextToken": "second-page"}
    client.list_journal_records.return_value = {"records": [{"agentSpaceId": SPACE, "executionId": "execution",
        "content": {"text": "AV-1 passed: desiredCount=2. No deviations."}}]}
    client.list_recommendations.return_value = {"recommendations": []}
    result = adapter.collect(selected, scheduled, observed)
    assert result["task"] == task and result["native_execution_id"] == "execution"
    if not execution:
        assert result["execution_lookup"] == observed.execution_lookup and "executionId" not in result["task"]


@pytest.mark.parametrize("fault", ["missing", "multiple", "foreign", "child", "changed_pin", "cursor", "foreign_linkage"])
def test_execution_fallback_never_selects_ambiguous_or_unrelated_native_work(fault):
    selected, scheduled, client, task, adapter = native_task_fixture(execution=False)
    item = {"agentSpaceId": SPACE, "executionId": "execution", "agentSubTask": "OperationalReview"}
    response = {"executions": [item]}
    if fault == "missing":
        response["executions"] = []
    elif fault == "multiple":
        response["executions"].append({**item, "executionId": "other"})
    elif fault == "foreign":
        item["agentSpaceId"] = "foreign"
    elif fault == "child":
        item["parentExecutionId"] = "parent"
    elif fault == "changed_pin":
        scheduled.native_execution_id = "original"
    elif fault == "cursor":
        response["nextToken"] = "repeating"
    else:
        client.list_goals.return_value = {"goals": [{**goal(), "goalId": "other-trigger"}]}
    client.list_executions.return_value = response
    if fault == "foreign_linkage":
        assert adapter.task(selected, scheduled) is None
        client.list_executions.assert_not_called()
    else:
        with pytest.raises(ValueError):
            adapter.task(selected, scheduled)
    client.list_journal_records.assert_not_called()


@pytest.mark.parametrize("fault", ["duplicate", "foreign_space", "wrong_type", "invalid_id", "changed_task", "wrong_task_type", "changed_pin"])
def test_direct_trigger_goal_link_rejects_ambiguous_foreign_or_changed_tasks(fault):
    selected, scheduled, client, task, adapter = native_task_fixture()
    if fault == "duplicate":
        client.list_goals.return_value["goals"].append(goal())
    elif fault == "foreign_space":
        client.list_goals.return_value["goals"][0]["agentSpaceArn"] = SPACE_ARN.replace("123456789012", "111122223333")
    elif fault == "wrong_type":
        client.list_goals.return_value["goals"][0]["goalType"] = "OTHER"
    elif fault == "invalid_id":
        client.list_goals.return_value["goals"][0]["lastTaskId"] = {"taskId": "task"}
    elif fault == "changed_task":
        task["taskId"] = "other"
    elif fault == "wrong_task_type":
        task["taskType"] = "INVESTIGATION"
    else:
        scheduled.native_task_id = "original"
    with pytest.raises(ReviewContractError):
        adapter.task(selected, scheduled)
    client.list_executions.assert_not_called()
    client.list_journal_records.assert_not_called()


def test_collect_rechecks_original_goal_task_link_after_trigger_retirement():
    selected, scheduled, client, task, adapter = native_task_fixture()
    observed = adapter.task(selected, scheduled)
    client.list_goals.return_value = {"goals": [goal("replacement")]}
    with pytest.raises(ReviewContractError):
        adapter.collect(selected, scheduled, observed)
    adapter.trigger.assert_called_with(selected, scheduled, scheduled.native_trigger_id)
    client.list_journal_records.assert_not_called()


def test_installed_sdk_resolves_custom_task_without_unmodeled_asset_or_metadata_fields():
    selected, scheduled = review(), schedule()
    client = boto3.client("devops-agent", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    adapter = OperationalReviewAdapter(client, SPACE, space_arn=SPACE_ARN, clock=lambda: NOW)
    adapter.trigger = Mock()
    task = {"agentSpaceId": SPACE, "taskId": "task", "executionId": "execution", "taskType": "CUSTOM", "status": "COMPLETED"}
    task.update(title="Custom review", priority="MEDIUM", createdAt=NOW, updatedAt=NOW, version=1)
    native_goal = {**goal(), "title": "Custom review", "content": {"description": "Review", "objectives": "Inspect selected service"}, "status": "ACTIVE",
                   "createdAt": NOW, "updatedAt": NOW, "version": 1}
    stub = Stubber(client)
    stub.add_response("list_goals", {"goals": [native_goal]}, {"agentSpaceId": SPACE, "limit": 100})
    stub.add_response("get_backlog_task", {"task": task}, {"agentSpaceId": SPACE, "taskId": "task"})
    with stub:
        observed = adapter.task(selected, scheduled)
        assert observed.native == task and observed.trigger_goal == native_goal
        assert observed.execution_id == "execution"
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("goals", [[], [goal(None)]])
def test_no_native_goal_task_yet_never_adopts_a_nearby_backlog_task(goals):
    selected, scheduled, client, _, adapter = native_task_fixture()
    client.list_goals.return_value = {"goals": goals}
    assert adapter.task(selected, scheduled) is None
    client.list_backlog_tasks.assert_not_called()
    client.get_backlog_task.assert_not_called()
