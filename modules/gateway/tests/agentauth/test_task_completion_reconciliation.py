"""A stopped report can be reconciled only from unchanged native completion proof."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.agentauth import task_completion_reconciliation as reconciliation
from src.agentauth.task_budget import TaskBudget, TaskBudgetError
from src.agentauth.task_completion_reconciliation import basis
from src.tasks.records import payload_digest
from src.tasks.store import TaskStoreError, _protected_grant_digest

TASK = "tsk_11111111-1111-4111-8111-111111111111"
ART = "art_11111111-1111-4111-8111-111111111111"


@pytest.fixture
def native():
    scope = {"tenant": "tenant", "canonical_principal": "human:owner"}
    identity = {"task_id": TASK, "invocation_id": "invocation", "generation": 1, "runtime_attempt_id": "attempt", **scope}
    grant = {
        **identity,
        "request_digest": "r",
        "persona": "agent-task-gpt-developer",
        "input": {},
        "model_binding": {},
        "limits": {},
        "capabilities": [],
        "repository_binding": {"alias": "repo", "binding": {"provider": "gitlab"}},
        "execution_capacity_released": True,
    }
    terminal = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
    expiry = int((terminal + timedelta(days=30)).timestamp())
    marker = {
        "schema_version": 1,
        "status": "complete",
        "inventory": [],
        "inventory_digest": payload_digest([]),
        "next_index": 0,
        "terminal_at": terminal.isoformat(),
        "content_expires_at": expiry,
        "tombstone_expires_at": int((terminal + timedelta(days=90)).timestamp()),
    }
    task = {
        **{key: identity[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")},
        "scope": scope,
        "persona": grant["persona"],
        "state": "failed",
        "recovery_required": False,
        "queue_ack_status": "confirmed",
        "child_exit": {"confirmed": True},
        "terminal_event_id": "terminal",
        "finalize_digest": "f" * 64,
        "error": {"code": "process_failed", "message": "Codex Task did not complete with validated output and current authority."},
        "grant_digest": _protected_grant_digest(grant),
        "artifact_retention": marker,
        "terminal_at": terminal.isoformat(),
        "content_expires_at": expiry,
        "input_payload": {"artifact_ids": [ART]},
    }

    def model(name, at):
        return {
            **{key: identity[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")},
            "scope": scope,
            "arrived_at": "MODEL#" + name,
            "turn_id": name,
            "claimed_at": at,
            "completed_at": at,
            "operation_status": "confirmed",
            "reservation_status": "settled",
            "usage_logged": True,
            "provider_request_id": name,
            "pricing_decision": {"confidence": "verified"},
        }

    old = model("a", "2026-01-01T00:00:00Z")
    final = model("b", "2026-01-01T00:00:30Z")
    report = {
        "summary": "Published the validated change.",
        "findings": [{"statement": "The enrolled check passed.", "evidence_refs": [ART]}],
        "uncertainties": ["Deployment is not verified."],
        "recommendations": [],
        "evidence_refs": [{"ref": ART, "source": "artifact", "artifact_id": ART}],
    }
    final["responses_response"] = {
        "status": "completed",
        "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": json.dumps(report)}]}],
    }
    publication = {"arrived_at": "PUBLICATION#v1", "operation_status": "confirmed", "binding": {"identity": identity}}
    publication["request_digest"] = payload_digest(publication["binding"])
    proof = {
        "status": "verified",
        "operations_digest": payload_digest([old]),
        "requirements": {"criterion": "check"},
        "publication_receipt": publication["request_digest"],
    }
    completion = {
        "arrived_at": "COMPLETION#v1",
        "runtime_attempt_id": "attempt",
        "result": proof,
        "receipt_id": payload_digest(proof),
        "observation_expires_at": "2026-01-01T00:00:25Z",
    }
    binding = {
        "identity": identity,
        "request": {"identity": identity, "operation": "repository-completion", "request_digest": None},
        "repository_binding": grant["repository_binding"],
        "operations_digest": proof["operations_digest"],
        "requirements": proof["requirements"],
        "publication_receipt": publication["request_digest"],
    }
    prep = {
        "arrived_at": "COMPLETION_PREPARATION#v1",
        "operation_status": "confirmed",
        "observation_generation": 1,
        "observation_history": [],
        "binding": binding,
        "request_digest": payload_digest(binding),
        "result": {**proof, "receipt_id": completion["receipt_id"]},
        "observation_expires_at": completion["observation_expires_at"],
    }
    validation = [
        {"arrived_at": "META", "validation_closed_attempt": "attempt", "scope": scope, "generation": 1, "validation_operation_count": 1},
        {"arrived_at": "VALIDATION#1", "phase": "completed", "identity": identity, "request": {}},
    ]
    validation[1]["request_digest"] = payload_digest({"identity": identity, "request": {}})
    return [task, grant, [completion, prep, old, final, publication], validation]


def test_retained_report_proof_preserves_terminal_task_and_original_receipts(native):
    before = deepcopy(native)
    result = basis(*native)
    assert result["task_state"] == "failed" and result["task_resumed"] is False
    assert result["report_turn_id"] == "b" and result["report"]["summary"] == "Published the validated change."
    assert result["original_completion_receipt"] == native[2][0]["receipt_id"]
    assert native == before


@pytest.mark.parametrize(
    "fault",
    [
        "running",
        "unreleased",
        "cleanup",
        "publication",
        "prior_operation",
        "unknown",
        "accounting",
        "write_after_completion",
        "validation_active",
        "observation_pending",
        "report_tools",
        "invented_citation",
        "bad_schema",
    ],
)
def test_unproven_work_cannot_be_reconciled(native, fault):
    task, grant, operations, validation = native
    final = operations[3]
    if fault == "running":
        task["state"] = "running"
    elif fault == "unreleased":
        grant["execution_capacity_released"] = False
    elif fault == "cleanup":
        task["child_exit"]["confirmed"] = False
    elif fault == "publication":
        operations[-1]["request_digest"] = "b" * 64
    elif fault == "prior_operation":
        operations[2]["turn_id"] = "tampered"
    elif fault == "unknown":
        final["operation_status"] = "unknown"
    elif fault == "accounting":
        final["reservation_status"] = "reserved"
    elif fault == "write_after_completion":
        operations.append({**final, "arrived_at": "TOOL#write", "tool": "repository.write", "is_error": False})
    elif fault == "validation_active":
        validation[0]["validation_active_operation"] = "active"
    elif fault == "observation_pending":
        operations[1]["operation_status"] = "pending"
    elif fault == "report_tools":
        final["responses_response"]["output"].append({"type": "function_call"})
    else:
        report = json.loads(final["responses_response"]["output"][0]["content"][0]["text"])
        if fault == "invented_citation":
            report["findings"][0]["evidence_refs"] = ["invented"]
        else:
            report["summary"] = ""
        final["responses_response"]["output"][0]["content"][0]["text"] = json.dumps(report)
    with pytest.raises((TaskStoreError, ValueError)):
        basis(*native)


@pytest.fixture
def reader(native, monkeypatch):
    task, grant, operations, validation = native
    grant.update(pk="grant-pk", sk="grant-sk")
    grant["limits"]["max_usd"] = 10
    task["grant_digest"] = _protected_grant_digest(grant)
    task["budget_reservation"] = {"reservation_id": "admission", "targets": []}
    for row in operations:
        if row["arrived_at"].startswith("MODEL#"):
            row["pricing_decision"]["ledger_cost_usd"] = "0.25"
    # Native completion includes the original model's settled cost.
    proof = operations[0]["result"]
    proof["operations_digest"] = payload_digest([operations[2]])
    operations[0]["receipt_id"] = payload_digest(proof)
    operations[1]["binding"]["operations_digest"] = proof["operations_digest"]
    operations[1]["request_digest"] = payload_digest(operations[1]["binding"])
    operations[1]["result"] = {**proof, "receipt_id": operations[0]["receipt_id"]}
    repository = Mock(table_name="operations", authority_table_name="authority")
    repository.read_task.return_value = task
    repository._get_authority.return_value = grant
    monkeypatch.setattr(reconciliation, "_inventory", lambda _, *, table, partition: validation if table == "validation" else operations)
    monkeypatch.setattr(reconciliation, "completion_policy", lambda *_: "validated-change")
    commands = Mock()
    commands.commands.return_value = []
    monkeypatch.setattr(reconciliation, "TaskCommands", lambda _: commands)
    raw = b"original evidence"
    record = SimpleNamespace(
        task_id=TASK, tenant_id="tenant", owner_principal_id="human:owner", version=1, content_sha256=hashlib.sha256(raw).hexdigest()
    )
    artifacts = Mock()
    artifacts.load_artifact.return_value = record
    artifacts.read_artifact.return_value = raw
    budget = TaskBudget(Mock(), reservations=Mock())
    budget.verify_settlement = AsyncMock()
    return SimpleNamespace(native=native, repository=repository, commands=commands, artifacts=artifacts, budget=budget)


@pytest.mark.parametrize("fault", [None, "bytes", "owner", "task_changed", "commands"])
def test_inspection_reads_original_artifact_bytes_and_fences_native_changes(reader, fault):
    h = reader
    task, grant, _, _ = h.native
    if fault == "bytes":
        h.artifacts.read_artifact.return_value = b"different bytes"
    elif fault == "owner":
        h.artifacts.load_artifact.return_value.owner_principal_id = "human:other"
    elif fault == "task_changed":
        h.repository.read_task.return_value = {**task, "version": 99}
    elif fault == "commands":
        h.commands.commands.return_value = [{"command": "cancel"}]

    def inspect():
        return reconciliation.inspect(h.repository, task, grant, artifacts=h.artifacts, validation_table="validation")

    if fault:
        with pytest.raises(TaskStoreError):
            inspect()
    else:
        assert inspect()["task_resumed"] is False
        h.artifacts.read_artifact.assert_called_once()


@pytest.mark.parametrize("fault", [None, "ledger_missing", "negative_cost", "changed_during_read"])
async def test_accounting_verifies_actual_ledger_and_preserves_native_snapshot(reader, fault):
    h = reader
    if fault == "negative_cost":
        h.native[2][3]["pricing_decision"]["ledger_cost_usd"] = "-1"
    snapshot = payload_digest(dict(zip(("task", "grant", "operations", "validation"), h.native, strict=True)))
    if fault == "ledger_missing":
        h.budget.verify_settlement.side_effect = TaskBudgetError("Ledger unavailable")
    elif fault == "changed_during_read":

        async def changed(*_):
            h.native[0]["version"] = 99

        h.budget.verify_settlement.side_effect = changed

    async def verify():
        await reconciliation.verify_accounting(h.repository, task_id=TASK, snapshot=snapshot, validation_table="validation", budget=h.budget)

    if fault:
        with pytest.raises((TaskStoreError, TaskBudgetError)):
            await verify()
    else:
        await verify()
        calls = h.budget.verify_settlement.await_args_list
        assert [call.args[:2] for call in calls] == [("a", Decimal("0.25")), ("b", Decimal("0.25")), ("admission", Decimal("0.50"))]
        assert all(call.args[2][0].entity_type == "run" for call in calls[:2])
