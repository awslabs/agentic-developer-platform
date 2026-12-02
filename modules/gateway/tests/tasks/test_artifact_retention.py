"""Bounded finalization and interrupted retention against real DynamoDB semantics."""

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from botocore.exceptions import EndpointConnectionError

from src.tasks import errors
from src.tasks.dynamo_read_store import artifact_object_key
from src.tasks.records import (
    META_SORT_KEY,
    base_item,
    payload_digest,
    task_artifact_partition,
    task_authority_partition,
    task_partition,
    task_run_grant_sort_key,
    work_shard,
)
from src.tasks.store import TaskStoreError, _deserialize, _serialize
from src.tasks.task_commands import TaskCommands
from tests.agentauth import test_task_runtime as runtime_fixtures

from . import test_store as store_fixtures
from .test_store import NOW
from .test_task_commands import accepted, admit, final_body, model, running, turn

client = store_fixtures.client
store = store_fixtures.store
runtime = runtime_fixtures.runtime


def artifacts(repository, req, count=205):
    """Include an input and a final report besides the per-tool result evidence."""
    scope = repository.read_task(req.task_id)["scope"]
    ids = []
    for index in range(count + 2):
        artifact_id = "art_" + str(uuid.UUID(int=index + 1, version=4))
        row = base_item(partition=task_artifact_partition(artifact_id), sort_key=META_SORT_KEY, record_type="TASK_ARTIFACT", scope=scope) | {
            "artifact_id": artifact_id,
            "task_id": req.task_id,
            "version": 1,
            "content_sha256": hashlib.sha256(str(index).encode()).hexdigest(),
            "content_type": "text/plain",
            "size_bytes": 8_000,
            "object_key": artifact_object_key(scope["tenant"], scope["canonical_principal"], artifact_id, 1),
            "binding_state": "bound",
            "artifact_kind": "input" if index == 0 else "result",
        }
        repository._client.put_item(TableName=repository.table_name, Item=_serialize(row))
        ids.append(artifact_id)
    repository._client.update_item(
        TableName=repository.table_name,
        Key=_serialize({"event_id": task_partition(req.task_id), "arrived_at": META_SORT_KEY}),
        UpdateExpression="SET artifact_ids = :inputs, result_artifact_ids = :results, result_artifact_bytes = :bytes",
        ExpressionAttributeValues=_serialize({":inputs": ids[:1], ":results": ids[1:], ":bytes": (count + 1) * 8_000}),
    )
    return ids


def prepared(repository, outcome="completed", count=205):
    req, service = accepted(repository)
    identity = running(repository, req)
    model(repository, req, turn(repository, req, 1))
    ids = artifacts(repository, req, count)
    body = final_body(identity)
    if outcome == "cancelled":
        admit(service, req, kind="cancel")
    if outcome == "completed":
        body["committed_result_refs"] = [ids[-1]]
        body["result"]["artifact_ids"] = [ids[-1]]
    else:
        body.update(outcome=outcome, result=None, error={"code": "cancelled_by_client" if outcome == "cancelled" else "process_failed"})
    return req, service, identity, body, ids


def row(repository, artifact_id):
    return repository._get(task_artifact_partition(artifact_id), META_SORT_KEY)


def retention_action(kwargs):
    for action in kwargs["TransactItems"]:
        update = action.get("Update", {})
        if update.get("ExpressionAttributeNames", {}).get("#retention") == "artifact_retention":
            values = _deserialize(update["ExpressionAttributeValues"])
            return values[":prior"] | {"status": values[":next_status"], "next_index": values[":next_index"]}
    return None


def terminal_action(kwargs):
    for action in kwargs["TransactItems"]:
        update = action.get("Update", {})
        for key, name in update.get("ExpressionAttributeNames", {}).items():
            if name == "artifact_retention" and key.startswith("#f"):
                return _deserialize(update["ExpressionAttributeValues"])[":v" + key[2:]]
    return None


def settlement(service, identity):
    return service.settlement(
        identity,
        {
            "stop_evidence": {"child_exit_confirmed": True, "workload_terminated": True, "observed_at": NOW.isoformat()},
            "queue_ack_status": "confirmed",
        },
    )


def assert_single_terminal(repository, req, outcome):
    task = repository.read_task(req.task_id)
    terminal = [
        event for event in repository.read_events(task_id=req.task_id) if event["type"] in {"task.completed", "task.failed", "task.cancelled"}
    ]
    assert [event["type"] for event in terminal] == ["task." + outcome]
    capacity = repository._get_authority("TASK_CAPACITY#" + task["capacity_scope_hash"], "ACTIVE")
    assert capacity["active_count"] == 0
    assert req.task_id not in capacity.get("reservations", {})


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
def test_hundreds_of_artifacts_finalize_with_bounded_transactions_and_single_release(store, monkeypatch, outcome):
    req, service, identity, body, ids = prepared(store, outcome)
    grant_key = {"pk": task_authority_partition(req.tenant), "sk": task_run_grant_sort_key(invocation_id=req.invocation_id, generation=1)}
    capacity_keys = ["TASK_CAPACITY#" + char * 64 for char in "123"]
    for key in capacity_keys:
        store._client.put_item(
            TableName=store.authority_table_name,
            Item=_serialize({"pk": key, "sk": "ACTIVE", "active_count": 1, "reservations": {req.task_id: req.invocation_id}}),
        )
    store._client.update_item(
        TableName=store.authority_table_name,
        Key=_serialize(grant_key),
        UpdateExpression="SET execution_capacity_keys = :keys",
        ExpressionAttributeValues=_serialize({":keys": capacity_keys}),
    )
    original_rows = [row(store, artifact_id) for artifact_id in ids]
    original = store._client.transact_write_items
    sizes = []

    def bounded(**kwargs):
        sizes.append(len(kwargs["TransactItems"]))
        assert len(kwargs["TransactItems"]) <= 100
        return original(**kwargs)

    monkeypatch.setattr(store._client, "transact_write_items", bounded)
    receipt = service.finalize(identity, body)
    assert service.finalize(identity, body) == receipt
    assert receipt["status"] == outcome
    assert max(sizes) == 100
    task = store.read_task(req.task_id)
    assert task["artifact_retention"]["status"] == "complete"
    assert task["artifact_retention"]["next_index"] == len(ids)
    assert task["result_artifact_bytes"] > 1048576  # Tool history is separate from the final-report size bound.
    for artifact_id, prior in zip(ids, original_rows):
        assert row(store, artifact_id) == prior | {"terminal_at": task["terminal_at"], "expires_at": task["content_expires_at"]}
    assert all(store._get_authority(key, "ACTIVE")["active_count"] == 0 for key in capacity_keys)
    settlement(service, identity)
    assert all(store._get_authority(key, "ACTIVE")["active_count"] == 0 for key in capacity_keys)
    assert_single_terminal(store, req, outcome)


@pytest.mark.parametrize("fault", ["after_terminal", "before_first", "after_first", "after_last", "after_complete"])
@pytest.mark.parametrize("resume", ["finalize", "settlement"])
def test_interrupted_retention_resumes_original_inventory_deadlines_and_receipt(store, monkeypatch, fault, resume):
    req, service, identity, body, ids = prepared(store, "failed", 110)
    original = store._client.transact_write_items
    fired = False

    def interrupted(**kwargs):
        nonlocal fired
        marker = retention_action(kwargs) or terminal_action(kwargs)
        target = marker and (
            (fault == "after_terminal" and marker["next_index"] == 0)
            or (fault in {"before_first", "after_first"} and marker["next_index"] == 99)
            or (fault == "after_last" and marker["next_index"] == len(ids) and marker["status"] == "pending")
            or (fault == "after_complete" and marker["status"] == "complete")
        )
        if target and not fired:
            fired = True
            if fault != "before_first":
                original(**kwargs)
            raise EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
        return original(**kwargs)

    monkeypatch.setattr(store._client, "transact_write_items", interrupted)
    with pytest.raises(errors.TaskApiError, match="retention remains unconfirmed|transaction could not be confirmed"):
        service.finalize(identity, body)
    task = store.read_task(req.task_id)
    assert task["state"] == "failed"
    marker = task["artifact_retention"]
    assert marker["next_index"] == (0 if fault in {"after_terminal", "before_first"} else 99 if fault == "after_first" else len(ids))
    if fault != "after_complete":
        assert "expires_at" not in task
        assert "expires_at" not in store._get(task["idempotency_partition"], META_SORT_KEY)
    store._clock = lambda: NOW + timedelta(days=2)
    if resume == "finalize":
        service.finalize(identity, body)
    else:
        settlement(service, identity)
    settled = store.read_task(req.task_id)
    assert settled["artifact_retention"] == marker | {"status": "complete", "next_index": len(ids)}
    assert settled["terminal_at"] == task["terminal_at"]
    assert all(row(store, artifact_id)["expires_at"] == int((NOW + timedelta(days=30)).timestamp()) for artifact_id in ids)
    assert settled["expires_at"] == int((NOW + timedelta(days=90)).timestamp())
    assert_single_terminal(store, req, "failed")
    with pytest.raises(errors.TaskApiError, match="different evidence"):
        service.finalize(identity, body | {"final_report_id": str(uuid.uuid4())})


def pause_after_terminal(service, identity, body, monkeypatch):
    original = service._reconcile_artifact_retention

    def unavailable(_):
        raise errors.prerequisite_unavailable("paused after terminal commit")

    monkeypatch.setattr(service, "_reconcile_artifact_retention", unavailable)
    with pytest.raises(errors.TaskApiError, match="paused after terminal"):
        service.finalize(identity, body)
    monkeypatch.setattr(service, "_reconcile_artifact_retention", original)


@pytest.mark.parametrize(
    "field,value",
    [
        ("scope", {"tenant": "other", "canonical_principal": "svc-principal-1"}),
        ("task_id", "another-task"),
        ("content_sha256", "b" * 64),
        ("version", 2),
        ("object_key", "other/object"),
        ("binding_state", "unclaimed"),
        ("artifact_kind", "input"),
        ("missing", None),
    ],
)
def test_changed_or_missing_artifact_binding_cannot_receive_retention_ttl(store, monkeypatch, field, value):
    req, service, identity, body, ids = prepared(store, "failed", 110)
    pause_after_terminal(service, identity, body, monkeypatch)
    key = _serialize({"event_id": task_artifact_partition(ids[1]), "arrived_at": META_SORT_KEY})
    if field == "missing":
        store._client.delete_item(TableName=store.table_name, Key=key)
    else:
        store._client.update_item(
            TableName=store.table_name,
            Key=key,
            UpdateExpression="SET #field = :value",
            ExpressionAttributeNames={"#field": field},
            ExpressionAttributeValues=_serialize({":value": value}),
        )
    with pytest.raises(errors.TaskApiError, match="retention remains unconfirmed"):
        service.finalize(identity, body)
    task = store.read_task(req.task_id)
    assert task["artifact_retention"]["next_index"] == 0
    assert "expires_at" not in task
    assert all("expires_at" not in (row(store, artifact_id) or {}) for artifact_id in ids)
    assert_single_terminal(store, req, "failed")


@pytest.mark.parametrize("when", ["before_terminal", "between_pages", "after_complete"])
def test_recovery_hold_clears_input_and_result_ttls_and_never_restamps(store, monkeypatch, when):
    req, service, identity, body, ids = prepared(store, "failed", 110)

    def latch():
        snapshot = store.read_task(req.task_id)
        store.mark_recovery_required(task_id=req.task_id, reason="independent_evidence_unconfirmed", expected_version=int(snapshot["version"]))

    original = store._client.transact_write_items
    fired = False

    def interleave(**kwargs):
        nonlocal fired
        result = original(**kwargs)
        marker = retention_action(kwargs)
        if marker and marker["status"] == "pending" and marker["next_index"] == 99 and not fired:
            fired = True
            latch()
        return result

    if when == "before_terminal":
        latch()
    elif when == "between_pages":
        monkeypatch.setattr(store._client, "transact_write_items", interleave)
    service.finalize(identity, body)
    if when == "after_complete":
        assert all("expires_at" in row(store, artifact_id) for artifact_id in ids)
        latch()
    service.finalize(identity, body)
    settlement(service, identity)
    task = store.read_task(req.task_id)
    assert task["recovery_required"] is True
    assert task["artifact_retention"]["status"] == "held"
    assert "expires_at" not in task
    assert "expires_at" not in store._get(task["idempotency_partition"], META_SORT_KEY)
    assert all("expires_at" not in row(store, artifact_id) for artifact_id in ids)
    assert_single_terminal(store, req, "failed")


def test_interrupted_hold_cleanup_is_resumed_by_settlement(store, monkeypatch):
    req, service, identity, body, ids = prepared(store, "failed", 110)
    service.finalize(identity, body)
    original = store._client.transact_write_items
    fired = False

    def interrupted(**kwargs):
        nonlocal fired
        marker = retention_action(kwargs)
        result = original(**kwargs)
        if marker and marker["status"] == "holding" and marker["next_index"] == 99 and not fired:
            fired = True
            raise EndpointConnectionError(endpoint_url="https://dynamodb.invalid")
        return result

    monkeypatch.setattr(store._client, "transact_write_items", interrupted)
    with pytest.raises(TaskStoreError, match="retention could not be confirmed"):
        store.mark_recovery_required(task_id=req.task_id, reason="unconfirmed", expected_version=int(store.read_task(req.task_id)["version"]))
    held = store.read_task(req.task_id)
    assert held["artifact_retention"]["status"] == "holding"
    assert held["artifact_retention"]["next_index"] == 99
    assert "expires_at" not in held
    settlement(service, identity)
    assert store.read_task(req.task_id)["artifact_retention"]["status"] == "held"
    assert all("expires_at" not in row(store, artifact_id) for artifact_id in ids)


def test_pending_retention_prevents_compaction_and_content_expiry(store, monkeypatch):
    req, service, identity, body, _ = prepared(store, "failed", 110)
    pause_after_terminal(service, identity, body, monkeypatch)
    original = store.read_task(req.task_id)
    with pytest.raises(TaskStoreError, match="not eligible"):
        store.compact_terminal_task(task_id=req.task_id, now=NOW + timedelta(days=31))
    with pytest.raises(TaskStoreError, match="not eligible"):
        store.expire_content_page(task_id=req.task_id, record_type="TASK_EVENTS", now=NOW + timedelta(days=31))
    with pytest.raises(TaskStoreError, match="not eligible"):
        store.compact_settled_work(work_id=req.dispatch_id, now=NOW + timedelta(days=31))
    assert store.read_task(req.task_id) == original
    service.finalize(identity, body)
    store.compact_terminal_task(task_id=req.task_id, now=NOW + timedelta(days=31))
    assert store.read_task(req.task_id)["history_expired"] is True


def test_cancellation_winning_terminal_cas_keeps_task_active_without_artifact_ttls(store, monkeypatch):
    req, service, identity, body, ids = prepared(store, "completed", 110)
    original = service._write
    raced = False

    def cancel(items):
        nonlocal raced
        if not raced:
            raced = True
            admit(service, req, kind="cancel")
        return original(items)

    monkeypatch.setattr(service, "_write", cancel)
    with pytest.raises(errors.TaskApiError, match="Cancellation"):
        service.finalize(identity, body)
    task = store.read_task(req.task_id)
    assert task["state"] == "cancel_requested"
    assert "artifact_retention" not in task
    assert all("expires_at" not in row(store, artifact_id) for artifact_id in ids)


@pytest.mark.parametrize(
    "mutation",
    ["schema_bool", "cursor_bool", "cursor_fraction", "digest", "duplicate", "order", "inventory", "deadline", "shape", "complete_incomplete"],
)
def test_malformed_retention_inventory_blocks_replay_and_compaction(store, monkeypatch, mutation):
    req, service, identity, body, _ = prepared(store, "failed", 2)
    pause_after_terminal(service, identity, body, monkeypatch)
    marker = store.read_task(req.task_id)["artifact_retention"]
    if mutation == "schema_bool":
        marker["schema_version"] = True
    elif mutation == "cursor_bool":
        marker["next_index"] = False
    elif mutation == "cursor_fraction":
        marker["next_index"] = 0.5
    elif mutation == "digest":
        marker["inventory_digest"] = "0" * 64
    elif mutation == "duplicate":
        marker["inventory"].append(marker["inventory"][0])
    elif mutation == "order":
        marker["inventory"].reverse()
    elif mutation == "inventory":
        marker["inventory"].pop()
    elif mutation == "deadline":
        marker["tombstone_expires_at"] += 86400
    elif mutation == "shape":
        marker = ["invalid"]
    elif mutation == "complete_incomplete":
        marker["status"] = "complete"
    if mutation in {"duplicate", "order", "inventory"}:
        marker["inventory_digest"] = payload_digest(marker["inventory"])
    store._client.update_item(
        TableName=store.table_name,
        Key=_serialize({"event_id": task_partition(req.task_id), "arrived_at": META_SORT_KEY}),
        UpdateExpression="SET artifact_retention = :marker",
        ExpressionAttributeValues=_serialize({":marker": marker}),
    )
    with pytest.raises(errors.TaskApiError, match="retention remains unconfirmed"):
        service.finalize(identity, body)
    with pytest.raises(TaskStoreError, match="inventory is invalid"):
        store.compact_terminal_task(task_id=req.task_id, now=NOW + timedelta(days=31))


def test_recovery_discovery_drains_pending_retention_after_execution_capacity_was_released(runtime, monkeypatch):
    from src.agentauth import task_execution_recovery as recovery

    runtime_service, pod, _ = runtime_fixtures._settlement_fixture(runtime)
    repository = runtime_service.repository
    identity = runtime_service.authenticate_settlement(pod=pod)
    ids = artifacts(repository, SimpleNamespace(task_id=identity.task_id), 110)
    service = TaskCommands(repository)
    body = final_body(identity) | {"outcome": "failed", "result": None, "error": {"code": "process_failed"}}
    pause_after_terminal(service, identity, body, monkeypatch)
    grant = repository._get_authority(
        task_authority_partition(identity.tenant), task_run_grant_sort_key(invocation_id=identity.invocation_id, generation=identity.generation)
    )
    assert grant["execution_capacity_released"] is True
    repository._client.update_item(
        TableName=repository.table_name,
        Key=_serialize({"event_id": task_partition(identity.task_id), "arrived_at": META_SORT_KEY}),
        UpdateExpression="SET queue_ack_status = :confirmed",
        ExpressionAttributeValues=_serialize({":confirmed": "confirmed"}),
    )

    async def budget(*_):
        return True

    def no_new_settlement(*_, **__):
        raise AssertionError("No capacity release or workload lookup is needed")

    monkeypatch.setattr(recovery, "settle_task_admission", budget)
    monkeypatch.setattr(recovery, "terminated_workload", no_new_settlement)
    monkeypatch.setattr(TaskCommands, "settlement", no_new_settlement)
    claim = next(item for item in repository.claim_due_work(shard=work_shard(identity.task_id), now=datetime.now(UTC)) if item["kind"] == "execution")
    result = asyncio.run(
        recovery.recover_execution(repository, SimpleNamespace(workloads=None), work_id=claim["work_id"], lease_token=claim["lease_token"])
    )
    assert result == ("confirmed", "failed")
    assert repository.read_task(identity.task_id)["artifact_retention"]["status"] == "complete"
    assert all("expires_at" in row(repository, artifact_id) for artifact_id in ids)
    assert "task_due" not in repository.resolve_work(claim["work_id"])
    assert all(repository._get_authority(key, "ACTIVE")["active_count"] == 0 for key in grant["execution_capacity_keys"])


def test_result_upload_racing_finalization_is_included_after_terminal_cas_retry(store, monkeypatch):
    req, service, identity, body, _ = prepared(store, "completed", 110)
    original = service._write
    new_id = "art_" + str(uuid.uuid4())
    snapshot = store.read_task(req.task_id)
    new_row = row(store, snapshot["result_artifact_ids"][-1]) | {
        "event_id": task_artifact_partition(new_id),
        "artifact_id": new_id,
        "content_sha256": "d" * 64,
    }
    raced = False

    def upload(items):
        nonlocal raced
        if not raced:
            raced = True
            store._client.transact_write_items(
                TransactItems=[
                    {"Put": {"TableName": store.table_name, "Item": _serialize(new_row)}},
                    {
                        "Update": {
                            "TableName": store.table_name,
                            "Key": _serialize({"event_id": task_partition(req.task_id), "arrived_at": META_SORT_KEY}),
                            "UpdateExpression": "SET result_artifact_ids = list_append(result_artifact_ids, :id) ADD #version :one",
                            "ExpressionAttributeNames": {"#version": "version"},
                            "ExpressionAttributeValues": _serialize({":id": [new_id], ":one": 1}),
                        }
                    },
                ]
            )
        return original(items)

    monkeypatch.setattr(service, "_write", upload)
    service.finalize(identity, body)
    task = store.read_task(req.task_id)
    assert new_id in [binding["artifact_id"] for binding in task["artifact_retention"]["inventory"]]
    assert row(store, new_id)["expires_at"] == task["content_expires_at"]
    assert_single_terminal(store, req, "completed")


def test_legacy_recovery_hold_also_clears_result_artifact_ttls_in_bounded_batches(store):
    req, service, identity, body, ids = prepared(store, "failed", 110)
    service.finalize(identity, body)
    store._client.update_item(
        TableName=store.table_name,
        Key=_serialize({"event_id": task_partition(req.task_id), "arrived_at": META_SORT_KEY}),
        UpdateExpression="REMOVE artifact_retention",
    )
    snapshot = store.read_task(req.task_id)
    store.mark_recovery_required(task_id=req.task_id, reason="legacy_evidence_unconfirmed", expected_version=int(snapshot["version"]))
    assert all("expires_at" not in row(store, artifact_id) for artifact_id in ids)


def test_largest_bounded_worker_inventory_fits_with_full_parent_payloads(store, monkeypatch):
    from moto.dynamodb.models import Item
    from moto.dynamodb.models.dynamo_type import DynamoType, LimitedSizeDict

    from .moto_item_copy import copy_item_attributes

    # Keep full payloads and real transaction semantics. Avoid Moto repeatedly
    # size-checking the same inventory while making rollback backup copies.
    monkeypatch.setattr(LimitedSizeDict, "__deepcopy__", copy_item_attributes, raising=False)

    # Host admits at most128 tool calls; publication produces two artifacts.
    # Include extra room for four inputs/eight final refs, and full-sized input,
    # board and terminal payloads. Artifact bodies stay in object storage.
    req, service, identity, body, _ = prepared(store, "failed", 270)
    store._client.update_item(
        TableName=store.table_name,
        Key=_serialize({"event_id": task_partition(req.task_id), "arrived_at": META_SORT_KEY}),
        UpdateExpression="SET input_payload = :input, task_board = :board",
        ExpressionAttributeValues=_serialize({":input": {"padding": "i" * 65536}, ":board": {"padding": "b" * 65536}}),
    )
    body["error"]["message"] = "e" * 65536
    service.finalize(identity, body)
    task = store.read_task(req.task_id)
    encoded = _serialize(task)
    physical_size = Item(DynamoType(encoded["event_id"]), DynamoType(encoded["arrived_at"]), encoded).size()
    assert physical_size < 400 * 1024
    assert task["artifact_retention"]["status"] == "complete"
    store.mark_recovery_required(task_id=req.task_id, reason="bounded_recovery", expected_version=int(task["version"]))
    assert store.read_task(req.task_id)["artifact_retention"]["status"] == "held"


def test_unstarted_cancellation_replay_finishes_interrupted_input_retention(store, monkeypatch):
    req, service = accepted(store)
    ids = artifacts(store, req, 2)
    store._client.update_item(
        TableName=store.table_name,
        Key=_serialize({"event_id": task_partition(req.task_id), "arrived_at": META_SORT_KEY}),
        UpdateExpression="SET artifact_ids = :ids, result_artifact_ids = :empty, result_artifact_bytes = :zero",
        ExpressionAttributeValues=_serialize({":ids": ids, ":empty": [], ":zero": 0}),
    )
    for artifact_id in ids:
        store._client.update_item(
            TableName=store.table_name,
            Key=_serialize({"event_id": task_artifact_partition(artifact_id), "arrived_at": META_SORT_KEY}),
            UpdateExpression="SET artifact_kind = :input",
            ExpressionAttributeValues=_serialize({":input": "input"}),
        )
    admit(service, req, kind="cancel")
    original = service._reconcile_artifact_retention

    def interrupted(_):
        raise errors.prerequisite_unavailable("input retention interrupted")

    monkeypatch.setattr(service, "_reconcile_artifact_retention", interrupted)
    with pytest.raises(errors.TaskApiError, match="retention interrupted"):
        service.cancel_unstarted(req.task_id)
    assert store.read_task(req.task_id)["state"] == "cancelled"
    monkeypatch.setattr(service, "_reconcile_artifact_retention", original)
    assert service.cancel_unstarted(req.task_id) is True
    assert store.read_task(req.task_id)["artifact_retention"]["status"] == "complete"
    assert all("expires_at" in row(store, artifact_id) for artifact_id in ids)
    assert_single_terminal(store, req, "cancelled")
