"""Confirmed Jira outcomes close; uncertain writes retain their original receipt."""

import hashlib
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException

from tools_facade.encoding import canonical
from tools_facade.executions import ATLASSIAN_READS, ATLASSIAN_WRITES, ExecutionStore
from tools_facade.reconciler import run_once


def owner():
    return SimpleNamespace(
        principal=SimpleNamespace(user_id="owner", tenant_id="tenant", team_id="team"),
        run_id=None, workload_id=None, run_expires_at=None, receipt_id="receipt",
    )


def root(store, identifier):
    return store._client().get_item(TableName=store._table(),
        Key={"execution_id": {"S": str(identifier)}}, ConsistentRead=True)["Item"]


def read_operation(store, tool, *, historical=False, execution_id=None):
    request = uuid4()
    identity = owner()
    key, operation, _ = store.claim(execution_id, request, tool, {"cloudId": "site"}, identity)
    store.dispatched(key)
    result = {"result": {"isError": True, "content": [{"type": "text", "text": "provider_contract_unverified"}]}}
    if historical:
        store._client().update_item(TableName=store._table(), Key={"execution_id": {"S": key}},
            UpdateExpression="SET #s = :confirmed, result_status = :error, result_json = :result",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":confirmed": {"S": "confirmed"}, ":error": {"S": "error"},
                                       ":result": {"S": json.dumps(result)}})
    else:
        store.confirmed(key, result)
    return identity, request, UUID(operation["operation_execution_id"]["S"])


@pytest.mark.parametrize("tool", sorted(ATLASSIAN_READS))
def test_confirmed_atlassian_read_failure_closes_without_changing_outcome(tool):
    store = ExecutionStore(clock=lambda: 1000)
    identity, request, identifier = read_operation(store, tool)
    recovered = store.lookup(identifier, request, tool, identity)
    assert recovered["status"]["S"] == "confirmed" and recovered["result_status"]["S"] == "error"
    assert root(store, identifier)["unresolved_operations"]["N"] == "0"
    assert store.confirm_closed(identifier, tool, identity)["cleanup_status"] == "confirmed"
    assert store.cleanup_proved(root(store, identifier))


def test_historical_failure_owner_recovery_is_atomic_and_idempotent(monkeypatch):
    store = ExecutionStore(clock=lambda: 1000)
    tool = "atlassian___search_jira"
    identity, request, identifier = read_operation(store, tool, historical=True)
    stranger = owner()
    stranger.principal.user_id = "someone-else"
    with pytest.raises(HTTPException) as denied:
        store.lookup(identifier, request, tool, stranger)
    assert denied.value.status_code == 404
    assert root(store, identifier)["unresolved_operations"]["N"] == "1"
    client = store._client()
    transaction = client.transact_write_items

    def competing_transaction_won(**kwargs):
        # DynamoDB atomically commits the winning request before rejecting this
        # stale one. Moto's rollback snapshot is not safe across real threads.
        transaction(**kwargs)
        raise ClientError({"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems")

    monkeypatch.setattr(store, "_client", lambda: client)
    monkeypatch.setattr(client, "transact_write_items", competing_transaction_won)
    recovered = store.lookup(identifier, request, tool, identity)
    assert recovered["read_error_settled"] == {"BOOL": True}
    monkeypatch.setattr(client, "transact_write_items", transaction)
    store.lookup(identifier, request, tool, identity)
    assert root(store, identifier)["unresolved_operations"]["N"] == "0"
    assert store.confirm_closed(identifier, tool, identity)["cleanup_status"] == "confirmed"


def test_settling_one_failed_read_does_not_retire_another_unknown_operation():
    store = ExecutionStore(clock=lambda: 1000)
    tool = "atlassian___search_jira"
    identity, request, identifier = read_operation(store, tool, historical=True)
    key, _, _ = store.claim(identifier, uuid4(), tool, {"cloudId": "site", "jql": "another"}, identity)
    store.dispatched(key)
    store.lookup(identifier, request, tool, identity)
    assert root(store, identifier)["unresolved_operations"]["N"] == "1"
    assert store.confirm_closed(identifier, tool, identity)["cleanup_status"] == "unknown"


def test_other_tool_error_keeps_its_existing_cleanup_contract():
    store = ExecutionStore(clock=lambda: 1000)
    identity, _, identifier = read_operation(store, "websearch___answer")
    assert root(store, identifier)["unresolved_operations"]["N"] == "1"
    assert store.confirm_closed(identifier, "websearch___answer", identity)["cleanup_status"] == "unknown"


def test_historical_untracked_read_error_is_returned_without_inventing_cleanup():
    store = ExecutionStore(clock=lambda: 1000)
    tool = "atlassian___search_jira"
    identity, request, identifier = read_operation(store, tool, historical=True)
    store._client().update_item(TableName=store._table(), Key={"execution_id": {"S": str(identifier)}},
        UpdateExpression="REMOVE operation_tracking, accepted_operations, unresolved_operations")
    operation = store.lookup(identifier, request, tool, identity)
    assert operation["result_status"] == {"S": "error"}
    assert "read_error_settled" not in operation
    assert store.confirm_closed(identifier, tool, identity)["cleanup_status"] == "unknown"


@pytest.mark.parametrize("tool", sorted(ATLASSIAN_WRITES))
@pytest.mark.parametrize("background", [False, True])
def test_jira_write_closes_only_after_confirmed_outcome_is_acknowledged(monkeypatch, tool, background):
    monkeypatch.setenv("ADP_TOOL_ADAPTER_RELEASE", json.dumps({
        "contract_version": "1.0", "source_revision": "a" * 40, "image_digest": "sha256:" + "b" * 64,
        "group": "tool-connectors", "group_generation": 1, "backend_generation": 1,
    }))
    identity, request = owner(), uuid4()
    arguments = {"cloudId": "site"}
    identity.atlassian_connection = {"id": "connection", "revision": "revision", "site_id": "site"}
    identity.connection_id = "connection"
    identity.atlassian_approval = {"tool": tool, "request_id": str(request),
        "payload_sha256": hashlib.sha256(canonical(arguments)).hexdigest(),
        "policy_revision": 1, "consent_source": "explicit"}
    store = ExecutionStore(clock=lambda: 1000)
    key, operation, _ = store.claim(None, request, tool, arguments, identity)
    identifier = UUID(operation["operation_execution_id"]["S"])
    store.dispatched(key)
    assert store.confirm_closed(identifier, tool, identity)["cleanup_status"] == "unknown"
    confirmed = store.confirmed(key, {"result": {"structuredContent": {"key": "APP-1"}}})
    assert store.confirm_closed(identifier, tool, identity)["cleanup_status"] == "unknown"
    store.finish_write_report(confirmed, recorded=True)
    assert store.finish_write_report(confirmed, recorded=True) is None
    assert root(store, identifier)["unresolved_operations"]["N"] == "0"
    assert root(store, identifier)["write_report_contract"] == {"S": "1"}
    if background:
        run_once(store=store, stop_provider=lambda _: pytest.fail("Jira closure must not call a provider"))
    else:
        assert store.confirm_closed(identifier, tool, identity)["cleanup_status"] == "confirmed"
    assert store.cleanup_proved(root(store, identifier))
    assert store.lookup(identifier, request, tool, identity)["result_status"]["S"] == "success"
    assert store.confirm_closed(identifier, tool, identity)["cleanup_status"] == "confirmed"
