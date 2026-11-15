"""Retry eligibility reads real native inventories and never manufactures cleanup."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import boto3
import pytest
from moto import mock_aws

from src.agentauth.task_budget import TaskBudget, TaskBudgetError
from src.agentauth.task_recovery_eligibility import inspect_recovery
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import _serialize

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
