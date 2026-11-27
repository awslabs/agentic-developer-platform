"""Stateless reads close only after every original operation is resolved."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from tools_facade.executions import STATELESS_READ_TOOLS, ExecutionStore
from tools_facade.reconciler import run_once

ATLASSIAN_READS = (
    "atlassian___search_jira", "atlassian___get_jira_issue",
    "atlassian___search_confluence", "atlassian___get_confluence_page",
    "atlassian___get_project_context",
)


def authority():
    return SimpleNamespace(
        principal=SimpleNamespace(tenant_id="tenant-one", user_id="person-one", team_id="team-one"),
        run_id=None, workload_id=None, run_expires_at=None, receipt_id="knowledge-fixture-receipt",
    )


def read_row(store, identifier):
    return store._client().get_item(
        TableName=store._table(), Key={"execution_id": {"S": str(identifier)}}, ConsistentRead=True,
    )["Item"]


@pytest.mark.parametrize("tool", sorted((STATELESS_READ_TOOLS | set(ATLASSIAN_READS)) - {"websearch___search"}))
@pytest.mark.parametrize("scheduled", [False, True])
def test_completed_stateless_read_closes_without_another_provider_call(tool, scheduled):
    store, decision = ExecutionStore(clock=lambda: 1000), authority()
    key, operation, _ = store.claim(None, uuid4(), tool, {"query": "private-fixture"}, decision)
    identifier = UUID(operation["operation_execution_id"]["S"])
    store.dispatched(key)
    store.confirmed(key, {"result": {"content": [{"type": "text", "text": "fixture result"}]}})
    assert store.stateless_ready(identifier)
    store.close(identifier, tool, decision)
    if scheduled:
        run_once(ExecutionStore(clock=lambda: 1001),
                 stop_provider=lambda *_: pytest.fail("read cleanup must not dispatch"))
    else:
        assert store.confirm_closed(identifier, tool, decision)["cleanup_status"] == "confirmed"
    row = read_row(store, identifier)
    assert store.cleanup_proved(row)
    assert row["accepted_operations"]["N"] == "1" and row["unresolved_operations"]["N"] == "0"
    assert row["cleanup_evidence"]["S"] == "all_operations_settled"


@pytest.mark.parametrize("fault,tool", [
    (fault, tool) for tool in ["knowledge___search", "knowledge___explain", *ATLASSIAN_READS]
    for fault in ["unknown", "failed", "sibling", "untracked"]
    if fault != "failed" or tool not in ATLASSIAN_READS
])
def test_read_cleanup_retains_unresolved_or_untracked_operations(fault, tool):
    store, decision = ExecutionStore(clock=lambda: 1000), authority()
    key, operation, _ = store.claim(None, uuid4(), tool, {"query": "original"}, decision)
    identifier = UUID(operation["operation_execution_id"]["S"])
    store.dispatched(key)
    if fault != "unknown":
        store.confirmed(key, {"result": {"isError": fault == "failed", "content": []}})
    if fault == "sibling":
        sibling, _, _ = store.claim(identifier, uuid4(), tool, {"query": "second"}, decision)
        store.dispatched(sibling)
    if fault == "untracked":
        store._client().update_item(
            TableName=store._table(), Key={"execution_id": {"S": str(identifier)}},
            UpdateExpression="REMOVE operation_tracking, accepted_operations, unresolved_operations",
        )
    assert not store.stateless_ready(identifier)
    store.close(identifier, tool, decision)
    assert store.confirm_closed(identifier, tool, decision)["cleanup_status"] == "unknown"
    run_once(ExecutionStore(clock=lambda: 1001))
    row = read_row(store, identifier)
    assert row["state"]["S"] == "closing" and not store.cleanup_proved(row)


@pytest.mark.parametrize("tool", [
    "atlassian___create_jira_issue", "atlassian___update_jira_issue",
    "atlassian___comment_jira_issue", "atlassian___transition_jira_issue",
    "atlassian___unreviewed_operation",
])
def test_atlassian_writes_without_report_contract_and_unknown_tools_cannot_use_read_cleanup(tool):
    store, decision = ExecutionStore(clock=lambda: 1000), authority()
    identifier = UUID(store.admit(None, tool, decision))
    store.close(identifier, tool, decision)
    row = read_row(store, identifier)
    assert not store.stateless_ready(identifier)
    assert not store.confirm_due_search(row)
    assert store.confirm_closed(identifier, tool, decision)["cleanup_status"] == "unknown"
    settled = {**row, "operation_tracking": {"S": "1"}, "accepted_operations": {"N": "1"},
               "unresolved_operations": {"N": "0"}}
    assert not store.tracked_reads_settled(settled)


@pytest.mark.parametrize("tool", ["knowledge___remember", "knowledge___experience"])
def test_unrelated_or_write_tools_cannot_inherit_stateless_read_cleanup(tool):
    store, decision = ExecutionStore(clock=lambda: 1000), authority()
    key, operation, _ = store.claim(None, uuid4(), tool, {}, decision)
    identifier = UUID(operation["operation_execution_id"]["S"])
    store.dispatched(key)
    with pytest.raises(HTTPException, match="knowledge memory completion unavailable"):
        store.confirmed(key, {"result": {"content": []}})
    store.close(identifier, tool, decision)
    assert not store.stateless_ready(identifier)
    assert not store.confirm_due_search(read_row(store, identifier))
    assert store.confirm_closed(identifier, tool, decision)["cleanup_status"] == "unknown"


@pytest.mark.parametrize("tool", ["credentials___assume_role", "credentials___materialize"])
def test_private_credentials_are_refused_before_generic_cleanup_tracking(tool, monkeypatch):
    store = ExecutionStore(clock=lambda: 1000)
    monkeypatch.setattr(store, "_client", lambda: pytest.fail("private delivery entered generic execution store"))
    with pytest.raises(HTTPException, match="private_credential_delivery_required") as failure:
        store.claim(None, uuid4(), tool, {}, authority())
    assert failure.value.status_code == 409


def test_confirmed_explanation_closes_original_execution_after_classification_fix(monkeypatch):
    import tools_facade.executions as executions

    tool = "knowledge___explain"
    store, decision = ExecutionStore(clock=lambda: 1000), authority()
    key, operation, _ = store.claim(None, uuid4(), tool, {"question": "How does this work?"}, decision)
    identifier = UUID(operation["operation_execution_id"]["S"])
    store.dispatched(key)
    store.confirmed(key, {"result": {"content": [{"type": "text", "text": "Cited evidence"}]}})
    # Reproduce the retained closing state from before the read classification fix.
    with monkeypatch.context() as old:
        old.setattr(executions, "STATELESS_READ_TOOLS", STATELESS_READ_TOOLS - {tool})
        old.setattr(executions, "SYNCHRONOUS_TOOLS", executions.SYNCHRONOUS_TOOLS - {tool})
        store.close(identifier, tool, decision)
        assert store.confirm_closed(identifier, tool, decision)["cleanup_status"] == "unknown"
    assert store.confirm_closed(identifier, tool, decision)["cleanup_status"] == "confirmed"
    row = read_row(store, identifier)
    assert row["accepted_operations"]["N"] == "1" and row["unresolved_operations"]["N"] == "0"
    assert row["cleanup_evidence"]["S"] == "all_operations_settled"
