"""Report continuation requires matching durable output and native result reads."""

import json
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src import l5_setup_report_recovery as recovery
from tests.products.test_l5_setup_execution import LOGS, TARGET, native_report
from tests.products.test_l5_setup_task_recovery import execution_tool


@pytest.fixture
def completed(monkeypatch):
    document = {"values": {"telemetry_arn": LOGS}}
    report = {**native_report(), "task": {"status": "COMPLETED"}, "native_job_ref": {"id": "native"}}
    report["journal_records"].append({"recordType": "investigation_summary", "content": "Verified controlled test."})
    contents = json.dumps(report).encode()
    reference = {"artifact_id": "artifact", "sha256": sha256(contents).hexdigest()}
    journal = {
        "phase": "ready",
        "plan": {"document": document},
        "configuration_revision": 2,
        "configuration_hash": "hash",
        "run_id": "run",
        "result_id": "result",
        "trigger_id": "trigger",
        "event_id": "event",
        "finding_count": 1,
        "report": reference,
    }
    saved = {"request": {"inputs": {"saved": True}}, "principal_id": "human:owner", "execution": journal}
    draft = SimpleNamespace(task=saved, tenant_id="tenant", product_id="product", project_id="project", owner_id="owner", values={}, revision=5)
    scope = SimpleNamespace(
        context={
            "context_id": "context",
            "current_values": {},
            "execution": {"configuration_id": "config", "binding_id": "binding", "resource_arn": TARGET},
        },
        current_source_digest="source",
    )
    monkeypatch.setattr(recovery, "prepared_scope", AsyncMock(return_value=scope))
    configuration = SimpleNamespace(configuration_id="config", owner_id="owner", current_revision=2, handoff_state="linked")
    version = SimpleNamespace(revision=2, hash="hash")
    run = SimpleNamespace(
        run_id="run",
        state="succeeded",
        configuration_id="config",
        binding_id="binding",
        trigger_id="trigger",
        admission={"event_id": "event"},
        native_job_ref=report["native_job_ref"],
    )
    result = {"result_id": "result", "run_id": "run", "finding_count": 1, "evidence_ref": reference}
    store = SimpleNamespace(
        get=AsyncMock(return_value=result),
        artifact=AsyncMock(return_value=(reference, contents)),
        findings=AsyncMock(return_value=[{"id": "finding"}]),
    )
    backend = SimpleNamespace(
        db=SimpleNamespace(refresh=AsyncMock()),
        store=SimpleNamespace(current=AsyncMock(return_value=(configuration, version))),
        get_run=AsyncMock(return_value=run),
        result_store=AsyncMock(return_value=store),
    )
    tool, model = execution_tool(document)
    tool.update(
        operation_status="confirmed",
        is_error=False,
        content=json.dumps({"artifact": reference, "result": {"evidence": [{"kind": "setup_execution", "value": journal}]}}),
    )
    evidence = {
        "task": {
            "input_payload": deepcopy(saved["request"]),
            "persona": "agent-task-gpt-l5-service-setup",
            "tool_grants": ["l5_setup.inspect", "l5_setup.execute"],
        },
        "unresolved_setup": [],
        "operations": [tool],
        "models": [model],
    }
    return SimpleNamespace(
        backend=backend,
        draft=draft,
        evidence=evidence,
        tool=tool,
        model=model,
        journal=journal,
        configuration=configuration,
        version=version,
        store=store,
        run=run,
        result=result,
        report=report,
        reference=reference,
    )


async def test_completed_report_proof_preserves_all_provider_and_task_state(completed):
    c = completed
    before = deepcopy((c.draft.task, c.evidence))
    proof = await recovery.completed_setup_proof(c.backend, c.draft, c.evidence)
    assert proof["provider_operations_permitted"] is False
    assert proof["configuration_revision"] == 2 and proof["finding_count"] == 1
    assert proof["report_sha256"] == c.reference["sha256"]
    assert (c.draft.task, c.evidence) == before
    c.store.artifact.assert_awaited_once_with("artifact")


@pytest.mark.parametrize(
    "change",
    [
        "lease",
        "pending",
        "stopped",
        "error",
        "phase",
        "unknown",
        "tool_output",
        "arguments",
        "model",
        "request",
        "revision",
        "owner",
        "handoff",
        "run",
        "binding",
        "event",
        "result",
        "hash",
        "findings",
        "telemetry",
        "summary",
    ],
)
async def test_completed_report_proof_refuses_changed_native_evidence(completed, change):
    c = completed
    if change in {"lease", "pending", "stopped", "error"}:
        c.journal[change] = True
    elif change == "phase":
        c.journal["phase"] = "testing"
    elif change == "unknown":
        c.evidence["unresolved_setup"] = [c.tool]
    elif change == "tool_output":
        c.tool["content"] = "{}"
    elif change == "arguments":
        c.tool["arguments_json"] = "{}"
    elif change == "model":
        c.model["responses_response"]["output"][0]["call_id"] = "other"
    elif change == "request":
        c.evidence["task"]["input_payload"] = {}
    elif change == "revision":
        c.version.revision = 3
    elif change == "owner":
        c.configuration.owner_id = "other"
    elif change == "handoff":
        c.configuration.handoff_state = "pending"
    elif change == "run":
        c.run.state = "running"
    elif change == "binding":
        c.run.binding_id = "other"
    elif change == "event":
        c.run.admission["event_id"] = "other"
    elif change == "result":
        c.result["run_id"] = "other"
    elif change == "hash":
        c.store.artifact.return_value = (c.reference, b"{}")
    elif change == "findings":
        c.store.findings.return_value = []
    else:
        report = deepcopy(c.report)
        if change == "telemetry":
            report["journal_records"] = report["journal_records"][-1:]
        else:
            report["journal_records"] = report["journal_records"][:-1]
        content = json.dumps(report).encode()
        c.reference["sha256"] = sha256(content).hexdigest()
        c.store.artifact.return_value = (c.reference, content)
        c.tool["content"] = json.dumps({"artifact": c.reference, "result": {"evidence": [{"kind": "setup_execution", "value": c.journal}]}})
    with pytest.raises(HTTPException):
        await recovery.completed_setup_proof(c.backend, c.draft, c.evidence)
