"""Retry eligibility reads real native inventories and never manufactures cleanup."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from src.agentauth.task_budget import TaskBudget, TaskBudgetError
from src.agentauth.task_recovery_eligibility import _inventory, inspect_recovery
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _deserialize, _serialize

TASK = "tsk_10000000-0000-4000-8000-000000000001"
IDENTITY = {
    "task_id": TASK,
    "invocation_id": "10000000-0000-4000-8000-000000000002",
    "generation": 1,
    "runtime_attempt_id": "10000000-0000-4000-8000-000000000003",
    "tenant": "tenant",
    "canonical_principal": "human:owner",
}


@pytest.fixture
def state():
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        for name in ("requests", "validation"):
            client.create_table(
                TableName=name,
                BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in ("event_id", "arrived_at")],
            )
        scope = {"tenant": "tenant", "canonical_principal": "human:owner"}
        task = {
            **IDENTITY,
            "scope": scope,
            "state": "failed",
            "version": 7,
            "queue_ack_status": "confirmed",
            "recovery_required": False,
            "child_exit": {"confirmed": True},
            "terminal_event_id": TASK + ":9",
            "finalize_digest": "a" * 64,
            "budget_reservation": {"reservation_id": "admission", "targets": []},
        }
        grant = {**IDENTITY, "execution_capacity_released": True, "limits": {"max_usd": "200"}}
        operation = {
            **IDENTITY,
            "scope": scope,
            "event_id": task_ops_partition(TASK),
            "arrived_at": "MODEL#first",
            "turn_id": "first",
            "operation_status": "confirmed",
            "handoff": "confirmed",
            "usage_logged": True,
            "provider_request_id": "native-provider-request",
            "reservation_status": "settled",
            "pricing_decision": {"confidence": "verified", "ledger_cost_usd": "1.25"},
        }
        native = {
            "event_id": task_partition(TASK),
            "arrived_at": "META",
            "scope": scope,
            "generation": 1,
            "runtime_attempt_id": IDENTITY["runtime_attempt_id"],
            "validation_closed_attempt": IDENTITY["runtime_attempt_id"],
            "validation_operation_count": 1,
        }
        request = {"check": "regression", "commit": "b" * 40}
        job = {
            "event_id": task_partition(TASK),
            "arrived_at": "VALIDATION#one",
            "operation_id": "one",
            "identity": IDENTITY,
            "request": request,
            "request_digest": payload_digest({"identity": IDENTITY, "request": request}),
            "phase": "cancelled",
        }
        repository = SimpleNamespace(
            _client=client,
            table_name="requests",
            read_task=Mock(side_effect=lambda _: deepcopy(task)),
            _get_authority=Mock(side_effect=lambda *_: deepcopy(grant)),
        )
        budget = TaskBudget(SimpleNamespace(), reservations=Mock())
        budget.verify_settlement = AsyncMock()
        budget.settle_admission = AsyncMock(side_effect=AssertionError("eligibility must not settle"))
        budget._initialize = AsyncMock(side_effect=AssertionError("eligibility must not initialize budgets"))

        def put():
            for table, row in (("requests", operation), ("validation", native), ("validation", job)):
                client.put_item(TableName=table, Item=_serialize(row))

        put()
        yield SimpleNamespace(
            repository=repository, task=task, grant=grant, operation=operation, native=native, job=job, client=client, budget=budget, put=put
        )


async def inspect(state, **kwargs):
    return await inspect_recovery(
        state.repository,
        task_id=TASK,
        tenant="tenant",
        principal="human:owner",
        budget=state.budget,
        validation_table=kwargs.pop("validation_table", "validation"),
        **kwargs,
    )


async def test_setup_continuation_requires_stable_native_proof_and_preserves_unknown_receipt(state):
    tool = {
        **state.operation,
        "arrived_at": "TOOL#setup",
        "tool": "l5_setup.execute",
        "operation_status": "unknown",
    }
    state.client.put_item(TableName="requests", Item=_serialize(tool))
    assert (await inspect(state))["blocker"]["code"] == "task_operation_outcome_unconfirmed"
    missing = AsyncMock(return_value=None)
    assert (await inspect(state, setup_reconciler=missing))["blocker"]["code"] == "task_setup_reconciliation_required"
    proof = {"configuration_effect": "not_committed", "configuration_hash": "c" * 64}
    reconciler = AsyncMock(return_value=proof)
    accepted = await inspect(state, setup_reconciler=reconciler)
    assert accepted["allowed"] is True
    assert accepted["proof"]["setup_reconciliation"] == proof
    assert reconciler.await_count == 2
    assert reconciler.await_args.args[0]["unresolved_setup"] == [tool]
    unchanged = state.client.get_item(TableName="requests", Key=_serialize({"event_id": tool["event_id"], "arrived_at": tool["arrived_at"]}))["Item"]
    assert _deserialize(unchanged) == tool
    assert (await inspect(state))["blocker"]["code"] == "task_operation_outcome_unconfirmed"
    reconciler.side_effect = [proof, {**proof, "configuration_hash": "d" * 64}]
    assert (await inspect(state, setup_reconciler=reconciler))["blocker"]["code"] == "task_recovery_changed"
    state.budget.settle_admission.assert_not_awaited()
    state.budget._initialize.assert_not_awaited()


async def test_completed_setup_still_requires_stable_native_proof_and_original_accounting(state):
    proof = {"contract": "l5-setup-completed-report-v1", "provider_operations_permitted": False}
    reconciler = AsyncMock(return_value=proof)
    accepted = await inspect(state, setup_reconciler=reconciler)
    assert accepted["allowed"] and accepted["proof"]["setup_reconciliation"] == proof
    assert reconciler.await_count == 2 and reconciler.await_args.args[0]["unresolved_setup"] == []
    reconciler.side_effect = [proof, {**proof, "changed": True}]
    assert (await inspect(state, setup_reconciler=reconciler))["blocker"]["code"] == "task_recovery_changed"
    state.budget.verify_settlement.side_effect = TaskBudgetError("unsettled")
    assert not (await inspect(state, setup_reconciler=AsyncMock(return_value=proof)))["allowed"]


async def test_completed_task_requires_explicit_setup_host_and_its_native_proof(state):
    state.task.update(state="completed", persona="agent-task-gpt-l5-service-setup")
    assert (await inspect(state))["blocker"]["code"] == "task_not_failed"
    missing = AsyncMock(return_value=None)
    assert not (await inspect(state, setup_reconciler=missing))["allowed"]
    proof = AsyncMock(return_value={"contract": "l5-setup-expired-reader-before-plan-v1"})
    assert (await inspect(state, setup_reconciler=proof))["allowed"]
    state.task["persona"] = "agent-task-codex-developer"
    assert (await inspect(state, setup_reconciler=proof))["blocker"]["code"] == "task_not_failed"


@pytest.mark.parametrize("gate", ["refusal", "unsettled", "active_validation", "other_tool"])
async def test_setup_native_proof_cannot_override_task_gates(state, gate):
    tool = {**state.operation, "arrived_at": "TOOL#setup", "tool": "l5_setup.execute", "operation_status": "unknown"}
    if gate == "refusal":
        state.operation["stop_reason"] = "refusal"
    elif gate == "unsettled":
        state.budget.verify_settlement.side_effect = TaskBudgetError("unsettled")
    elif gate == "active_validation":
        state.native["validation_active_operation"] = "active"
    else:
        tool["tool"] = "l5_setup.inspect"
    state.put()
    state.client.put_item(TableName="requests", Item=_serialize(tool))
    result = await inspect(state, setup_reconciler=AsyncMock(return_value={"configuration_effect": "not_committed"}))
    assert result["allowed"] is False


@pytest.mark.parametrize("change", [None, "tool", "grant", "transport", "shape", "persona", "unexpected_validation"])
async def test_only_frozen_intrinsic_setup_can_have_no_validation_executor(state, change):
    from src.agentauth.task_model_input import TASK_MODEL_INPUT_REQUEST_SHAPE

    for row in (state.native, state.job):
        state.client.delete_item(TableName="validation", Key=_serialize({k: row[k] for k in ("event_id", "arrived_at")}))
    state.task.update(
        persona="agent-task-gpt-l5-service-setup",
        tool_grants=["l5_setup.execute", "l5_setup.inspect"],
        input_payload={"inputs": {"l5_setup": {"discovery": {"version": 2}, "execution": {"mode": "configure_and_test"}}}},
    )
    state.grant.update(
        persona=state.task["persona"],
        tool_grants=deepcopy(state.task["tool_grants"]),
        model_binding={"transport": "openai_responses", "request_shape_version": TASK_MODEL_INPUT_REQUEST_SHAPE},
    )
    if change == "tool":
        state.task["tool_grants"].append("validation.run")
        state.grant["tool_grants"] = deepcopy(state.task["tool_grants"])
    elif change == "grant":
        state.grant["tool_grants"] = []
    elif change == "persona":
        state.task["persona"] = state.grant["persona"] = "agent-task-gpt-developer"
    elif change in {"transport", "shape"}:
        state.grant["model_binding"]["request_shape_version" if change == "shape" else change] = "unqualified"
    elif change == "unexpected_validation":
        state.client.put_item(TableName="validation", Item=_serialize(state.job))
    tool = {**state.operation, "arrived_at": "TOOL#setup", "tool": "l5_setup.execute", "operation_status": "unknown"}
    state.client.put_item(TableName="requests", Item=_serialize(tool))
    result = await inspect(state, setup_reconciler=AsyncMock(return_value={"configuration_effect": "not_committed"}))
    assert result["allowed"] is (change is None)
    if change is None:
        assert result["proof"]["validation_mode"] == "not_admitted_by_frozen_setup_contract"
    assert (await inspect(state))["allowed"] is False


def source_preparation(state, *, status="pending", expired=True):
    now = datetime.now(UTC)
    stamp = (now + timedelta(seconds=-60 if expired else 60)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    frozen = {"alias": "fixture", "binding": {"source_revision": "a" * 40}}
    state.grant["repository_binding"] = frozen
    binding = {"identity": IDENTITY, "repository_binding": frozen}
    digest = payload_digest(binding)
    row = {
        "event_id": task_ops_partition(TASK),
        "arrived_at": "SOURCE_PREPARATION#" + digest,
        "record_type": "TASK_SOURCE_PREPARATION",
        "schema_version": "1.0",
        "binding": binding,
        "request_digest": digest,
        "owner_token": "10000000-0000-4000-8000-000000000004",
        "operation_status": status,
        "deadline_at": stamp,
        "lease_expires_at": stamp,
        "worker_authorized_until": stamp,
        "selected_commit": "a" * 40,
    }
    source = {
        "event_id": task_ops_partition(TASK),
        "arrived_at": "SOURCE#" + digest,
        "record_type": "TASK_SOURCE",
        "schema_version": "1.0",
        "binding": binding,
        "commit": "a" * 40,
    }
    return row, source


@pytest.mark.parametrize("status", ["pending", "confirmed"])
async def test_closed_source_preparation_preserves_original_row_and_full_inventory_proof(state, status):
    row, source = source_preparation(state, status=status)
    state.client.put_item(TableName="requests", Item=_serialize(row))
    if status == "confirmed":
        state.client.put_item(TableName="requests", Item=_serialize(source))
    before = state.client.scan(TableName="requests")["Items"]
    result = await inspect(state)
    assert result["allowed"] is True
    assert state.client.scan(TableName="requests")["Items"] == before
    assert row["operation_status"] == status
    state.budget.settle_admission.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "active",
        "lease_active",
        "authorization_active",
        "foreign_identity",
        "foreign_binding",
        "bad_digest",
        "bad_key",
        "wrong_type",
        "wrong_schema",
        "bad_owner",
        "bad_time",
        "selected_commit",
        "unknown",
        "unexpected_field",
        "confirmed_missing_source",
        "confirmed_wrong_source",
        "pending_with_source",
        "duplicate",
    ],
)
async def test_source_preparation_cannot_bypass_native_recovery(state, fault):
    row, source = source_preparation(state)
    extra = []
    if fault == "active":
        row, source = source_preparation(state, expired=False)
    elif fault in {"lease_active", "authorization_active"}:
        field = "lease_expires_at" if fault == "lease_active" else "worker_authorized_until"
        row[field] = (datetime.now(UTC) + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    elif fault == "foreign_identity":
        row["binding"]["identity"] = {**IDENTITY, "runtime_attempt_id": "other"}
    elif fault == "foreign_binding":
        row["binding"]["repository_binding"] = {"alias": "other", "binding": {}}
    elif fault == "bad_digest":
        row["request_digest"] = "0" * 64
    elif fault == "bad_key":
        row["arrived_at"] = "SOURCE_PREPARATION#arbitrary"
    elif fault == "wrong_type":
        row["record_type"] = "OTHER"
    elif fault == "wrong_schema":
        row["schema_version"] = "2.0"
    elif fault == "bad_owner":
        row["owner_token"] = None
    elif fault == "bad_time":
        row["deadline_at"] = "2026-01-01T00:00:00Z"
    elif fault == "selected_commit":
        row["selected_commit"] = "b" * 40
    elif fault == "unknown":
        row["operation_status"] = "unknown"
    elif fault == "unexpected_field":
        row["mutable_work"] = True
    elif fault.startswith("confirmed_"):
        row["operation_status"] = "confirmed"
        if fault == "confirmed_wrong_source":
            source["commit"] = "b" * 40
            extra.append(source)
    elif fault == "pending_with_source":
        extra.append(source)
    elif fault == "duplicate":
        extra.append({**row, "arrived_at": "SOURCE_PREPARATION#" + "0" * 64})
    for item in [row, *extra]:
        state.client.put_item(TableName="requests", Item=_serialize(item))
    result = await inspect(state)
    assert result["allowed"] is False and result["blocker"]["code"] == "task_source_preparation_unconfirmed"
    state.budget.verify_settlement.assert_not_awaited()


@pytest.mark.parametrize("status", ["pending", "confirmed", "failed", "unknown"])
async def test_completion_preparation_never_authorizes_another_repair(state, status):
    row = {
        "event_id": task_ops_partition(TASK),
        "arrived_at": "COMPLETION_PREPARATION#" + "a" * 64,
        "record_type": "TASK_COMPLETION_PREPARATION",
        "operation_status": status,
    }
    state.client.put_item(TableName="requests", Item=_serialize(row))
    result = await inspect(state)
    assert result["allowed"] is False and result["blocker"]["code"] == "task_publication_reconciliation_required"
    state.budget.verify_settlement.assert_not_awaited()


async def test_eligibility_requires_real_closed_inventory_and_read_only_ledger_proof(state):
    before = {table: state.client.scan(TableName=table)["Items"] for table in ("requests", "validation")}
    state.client.query = Mock(wraps=state.client.query)
    state.client.get_item = Mock(wraps=state.client.get_item)
    result = await inspect(state)
    assert result["allowed"] is True and result["proof"]["priced_total_usd"] == "1.25"
    assert result["proof"]["identity"] == IDENTITY
    calls = state.budget.verify_settlement.await_args_list
    assert [(call.args[0], call.args[1]) for call in calls] == [("first", Decimal("1.25")), ("admission", Decimal("1.25"))]
    assert {table: state.client.scan(TableName=table)["Items"] for table in before} == before
    state.budget.settle_admission.assert_not_called()
    state.budget._initialize.assert_not_called()
    assert all(call.kwargs["ConsistentRead"] is True for call in state.client.query.call_args_list + state.client.get_item.call_args_list)
    assert {call.kwargs["TableName"] for call in state.client.query.call_args_list} == {"requests", "validation"}


@pytest.mark.parametrize(
    "fault",
    [
        "cancelled",
        "running",
        "no_exit",
        "queue",
        "recovery",
        "capacity",
        "model_unknown",
        "unpriced",
        "unlogged",
        "no_provider",
        "no_closure",
        "active_job",
        "running_job",
        "unknown_job",
        "count",
        "foreign_job",
        "bad_job_digest",
        "publication",
        "tool_unknown",
        "foreign_owner",
    ],
)
async def test_native_uncertainty_and_wrong_ownership_cannot_admit_successor(state, fault):
    if fault in {"cancelled", "running"}:
        state.task["state"] = fault
    elif fault == "no_exit":
        state.task["child_exit"]["confirmed"] = False
    elif fault == "queue":
        state.task["queue_ack_status"] = "unknown"
    elif fault == "recovery":
        state.task["recovery_required"] = True
    elif fault == "capacity":
        state.grant["execution_capacity_released"] = False
    elif fault == "model_unknown":
        state.operation["operation_status"] = "unknown"
    elif fault == "unpriced":
        state.operation["pricing_decision"]["confidence"] = "unknown"
    elif fault == "unlogged":
        state.operation["usage_logged"] = False
    elif fault == "no_provider":
        state.operation["provider_request_id"] = None
    elif fault == "no_closure":
        del state.native["validation_closed_attempt"]
    elif fault == "active_job":
        state.native["validation_active_operation"] = "one"
    elif fault in {"running_job", "unknown_job"}:
        state.job["phase"] = fault.removesuffix("_job")
    elif fault == "count":
        state.native["validation_operation_count"] = 2
    elif fault == "foreign_job":
        state.job["identity"] = {**IDENTITY, "runtime_attempt_id": "other"}
    elif fault == "bad_job_digest":
        state.job["request_digest"] = "c" * 64
    elif fault == "publication":
        state.client.put_item(TableName="requests", Item=_serialize({"event_id": task_ops_partition(TASK), "arrived_at": "PUBLICATION#v1"}))
    elif fault == "tool_unknown":
        state.client.put_item(TableName="requests", Item=_serialize({**state.operation, "arrived_at": "TOOL#one", "operation_status": "unknown"}))
    else:
        state.task["scope"] = {"tenant": "other", "canonical_principal": "human:owner"}
    state.put()
    assert (await inspect(state))["allowed"] is False
    state.budget.settle_admission.assert_not_called()


async def test_missing_reader_or_settlement_cannot_be_interpreted_as_zero_cost(state):
    assert (await inspect(state, validation_table=""))["blocker"]["code"] == "task_validation_inventory_unavailable"
    state.budget.verify_settlement.side_effect = TaskBudgetError("ledger absent")
    result = await inspect(state)
    assert result["allowed"] is False and result["blocker"]["code"] == "task_budget_settlement_unconfirmed"
    assert "proof" not in result


@pytest.mark.parametrize("audit_state", ["absent", "malformed", "different_call"])
async def test_unknown_board_update_needs_exact_audited_closure_without_mutating_history(state, audit_state):
    from src.agentauth.task_board_update_recovery import audit_key

    tool = {
        **state.operation,
        "arrived_at": "TOOL#one",
        "tool": "task_board.update",
        "call_id": "original-call",
        "operation_status": "unknown",
        "content": None,
        "automatic_replay_permitted": False,
    }
    state.client.put_item(TableName="requests", Item=_serialize(tool))
    if audit_state != "absent":
        state.client.put_item(
            TableName="requests",
            Item=_serialize(
                {
                    "event_id": task_ops_partition(TASK),
                    "arrived_at": audit_key("original-call" if audit_state == "malformed" else "another-call"),
                    "phase": "complete",
                }
            ),
        )
    before = state.client.scan(TableName="requests")["Items"]
    result = await inspect(state)
    assert result["allowed"] is False
    assert result["blocker"]["code"] == "task_operation_outcome_unconfirmed"
    assert state.client.scan(TableName="requests")["Items"] == before
    state.budget.verify_settlement.assert_not_awaited()
    state.budget.settle_admission.assert_not_called()


async def test_confirmed_provider_refusal_blocks_retry_even_after_accounting_settles(state):
    state.operation.update(stop_reason="refusal", content=[])
    state.put()
    before = state.client.scan(TableName="requests")["Items"]
    result = await inspect(state)
    assert result["allowed"] is False and result["blocker"]["code"] == "task_model_provider_refused"
    assert state.client.scan(TableName="requests")["Items"] == before
    state.budget.settle_admission.assert_not_called()


async def test_provider_not_started_requires_explicit_rejected_no_send_receipt(state):
    state.operation.update(operation_status="rejected", handoff="not_started", reservation_status="not_reserved", pricing_decision=None)
    state.put()
    result = await inspect(state)
    assert result["allowed"] is True and result["proof"]["priced_total_usd"] == "0"
    state.operation["handoff"] = "unknown"
    state.put()
    assert (await inspect(state))["allowed"] is False


async def test_eligibility_rechecks_inventories_after_ledger_read_and_rejects_a_race(state):
    async def changed(*_):
        state.native["validation_active_operation"] = "late-unconfirmed"
        state.put()

    state.budget.verify_settlement.side_effect = changed
    result = await inspect(state)
    assert result["allowed"] is False and result["blocker"]["code"] == "task_recovery_changed"


@pytest.mark.parametrize(
    "marker",
    [
        None,
        {},
        {"schema_version": 1, "status": "pending"},
        {"schema_version": 1, "status": "holding"},
        {"schema_version": 1, "status": "held"},
        {"schema_version": 2, "status": "complete"},
    ],
)
async def test_linked_retry_requires_completed_native_artifact_retention(state, marker):
    state.task["artifact_retention"] = marker
    result = await inspect(state)
    assert result["allowed"] is False and result["blocker"]["code"] == "task_artifact_retention_unconfirmed"
    state.budget.verify_settlement.assert_not_called()


def complete_retention(state, inventory):
    terminal = datetime(2026, 11, 13, tzinfo=UTC)
    state.task.update(
        terminal_at=terminal.isoformat(),
        content_expires_at=int((terminal + timedelta(days=30)).timestamp()),
        result_artifact_ids=[entry["artifact_id"] for entry in inventory],
    )
    state.task["artifact_retention"] = {
        "schema_version": 1,
        "status": "complete",
        "inventory": inventory,
        "inventory_digest": payload_digest(inventory),
        "next_index": len(inventory),
        "terminal_at": state.task["terminal_at"],
        "content_expires_at": state.task["content_expires_at"],
        "tombstone_expires_at": int((terminal + timedelta(days=90)).timestamp()),
    }


async def test_completed_retention_is_eligible_but_ledger_read_race_is_not(state):
    complete_retention(state, [])
    assert (await inspect(state))["allowed"] is True

    async def changed(*_):
        state.task["artifact_retention"]["status"] = "holding"

    state.budget.verify_settlement.side_effect = changed
    result = await inspect(state)
    assert result["allowed"] is False and result["blocker"]["code"] == "task_recovery_changed"


@pytest.mark.parametrize(
    "change",
    [
        {"inventory_digest": "forged"},
        {"next_index": 0},
        {"next_index": True},
        {"inventory": None},
        {"content_expires_at": 1},
        {"tombstone_expires_at": 1},
    ],
)
async def test_completed_retention_requires_matching_full_inventory_receipt(state, change):
    inventory = [{"artifact_id": "art_10000000-0000-4000-8000-000000000004", "content_sha256": "f" * 64, "metadata": {}}]
    complete_retention(state, inventory)
    assert (await inspect(state))["allowed"] is True
    state.task["artifact_retention"].update(change)
    assert (await inspect(state))["blocker"]["code"] == "task_artifact_retention_unconfirmed"


@pytest.mark.parametrize("table", ["requests", "validation"])
@pytest.mark.parametrize("changed", [False, True])
async def test_inventory_over_one_megabyte_is_complete_and_rechecked_after_settlement(state, table, changed):
    partition = task_ops_partition(TASK) if table == "requests" else task_partition(TASK)
    for index in range(12):
        row = {"event_id": partition, "arrived_at": f"TRACE#{index:04d}", "payload": "x" * 100_000}
        if table == "validation":
            row.update(state.job, arrived_at=f"VALIDATION#{index:04d}", operation_id=str(index))
        state.client.put_item(TableName=table, Item=_serialize(row))
    if table == "validation":
        state.native["validation_operation_count"] = 13
        state.put()

    original_query = state.client.query
    expected_rows = []
    arguments = {
        "TableName": table,
        "KeyConditionExpression": "event_id = :task",
        "ExpressionAttributeValues": _serialize({":task": partition}),
        "ConsistentRead": True,
    }
    while True:
        page = original_query(**arguments)
        expected_rows.extend(_deserialize(item) for item in page["Items"])
        if not page.get("LastEvaluatedKey"):
            break
        arguments["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    async def update_late_page(*_):
        state.client.put_item(TableName=table, Item=_serialize({**row, "payload": "changed" + "x" * 100_000}))

    if changed:
        state.budget.verify_settlement.side_effect = update_late_page
    state.client.query = Mock(wraps=original_query)
    result = await inspect(state)
    calls = [call.kwargs for call in state.client.query.call_args_list if call.kwargs["TableName"] == table]
    assert len(calls) == 4 and all(call["ConsistentRead"] is True for call in calls)
    assert sum("ExclusiveStartKey" in call for call in calls) == 2
    assert all(call["Limit"] < 512 for call in calls if "ExclusiveStartKey" in call)
    state.budget.settle_admission.assert_not_called()
    if changed:
        assert result["blocker"]["code"] == "task_recovery_changed" and "proof" not in result
    elif table == "requests":
        assert result["allowed"] is True
        assert result["proof"]["operation_inventory_sha256"] == payload_digest(expected_rows)
    else:
        assert result["allowed"] is True
        assert result["proof"]["validation_inventory_sha256"] == payload_digest(
            {"meta": state.native, "jobs": [item for item in expected_rows if item["arrived_at"].startswith("VALIDATION#")]}
        )


@pytest.mark.parametrize("count", [511, 512, 513])
def test_inventory_retains_total_row_bound_across_pages(count):
    rows = [{"event_id": "partition", "arrived_at": f"TOOL#{index:04d}"} for index in range(count)]
    pages = [
        {"Items": [_serialize(row) for row in rows[:300]], "LastEvaluatedKey": _serialize(rows[299])},
        {"Items": [_serialize(row) for row in rows[300:]]},
    ]
    repository = SimpleNamespace(_client=SimpleNamespace(query=Mock(side_effect=pages)))
    if count == 511:
        assert _inventory(repository, table="table", partition="partition") == rows
    else:
        with pytest.raises(TaskStoreError, match="exceeds its bound"):
            _inventory(repository, table="table", partition="partition")
    assert repository._client.query.call_count == 2
    assert repository._client.query.call_args.kwargs["Limit"] == 212


@pytest.mark.parametrize("fault", ["duplicate", "backwards", "repeated_cursor", "skipped_cursor", "empty_page", "foreign", "wrong_prefix"])
def test_inventory_rejects_duplicate_or_unprogressing_pages(fault):
    first = {"event_id": "partition", "arrived_at": "TOOL#b"}
    second = {**first, "arrived_at": "TOOL#c"}
    first_page = {"Items": [_serialize(first)], "LastEvaluatedKey": _serialize(first)}
    second_page = {"Items": [_serialize(second)]}
    if fault == "duplicate":
        second_page["Items"] = [_serialize(first)]
    elif fault == "backwards":
        second_page["Items"] = [_serialize({**first, "arrived_at": "TOOL#a"})]
    elif fault == "repeated_cursor":
        second_page["LastEvaluatedKey"] = _serialize(first)
    elif fault == "skipped_cursor":
        first_page["LastEvaluatedKey"] = _serialize(second)
    elif fault == "empty_page":
        first_page["Items"] = []
    elif fault == "foreign":
        second_page["Items"] = [_serialize({**second, "event_id": "other"})]
    else:
        second_page["Items"] = [_serialize({**second, "arrived_at": "WRONG#c"})]
    repository = SimpleNamespace(_client=SimpleNamespace(query=Mock(side_effect=[first_page, second_page])))
    with pytest.raises(TaskStoreError):
        _inventory(repository, table="table", partition="partition", prefix="TOOL#")
    assert repository._client.query.call_count <= 2


async def test_later_page_read_failure_never_returns_partial_eligibility(state):
    row = _serialize(state.operation)
    state.client.query = Mock(
        side_effect=[
            {"Items": [row], "LastEvaluatedKey": _serialize({key: state.operation[key] for key in ("event_id", "arrived_at")})},
            ClientError({"Error": {"Code": "AccessDeniedException", "Message": "second page unavailable"}}, "Query"),
        ]
    )
    result = await inspect(state)
    assert result["allowed"] is False and result["blocker"]["code"] == "task_recovery_unconfirmed"
    assert "proof" not in result
    state.budget.verify_settlement.assert_not_awaited()
