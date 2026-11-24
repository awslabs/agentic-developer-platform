"""Only an accounted, no-effect expired-reader stop can retain discovery."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src import l5_setup_discovery_recovery as recovery
from tests.products.test_l5_setup_task_recovery import execution_tool


@pytest.fixture
def stopped(monkeypatch):
    values = {"resource_arn": "workload", "binding_id": "binding"}
    document = {"values": values, "notes": ["Original plan"]}
    journal = {
        "phase": "discovering",
        "effects": {},
        "configuration_revision": 1,
        "configuration_hash": "hash",
        "error": {"code": "setup_reader_verification_required", "retryable": False},
    }
    saved = {"request": {"prepared": True}, "principal_id": "human:owner", "execution": journal}
    draft = SimpleNamespace(task=saved, tenant_id="tenant", product_id="p", project_id="j", owner_id="owner", values={}, revision=2)
    reader = {"verified": True, "resource_arn": "workload", "valid_until": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()}
    context = {
        "context_id": "context",
        "current_values": {},
        "execution": {**values, "configuration_id": "config", "configuration_revision": 1, "configuration_hash": "hash"},
        "evidence": [{"kind": "reader_capabilities", "value": reader}],
    }
    scope = SimpleNamespace(context=context, current_source_digest="source")
    monkeypatch.setattr(recovery, "prepared_scope", AsyncMock(return_value=scope))
    monkeypatch.setattr(recovery, "plan_document", lambda scope, doc: (doc, scope.context))
    monkeypatch.setattr(recovery, "no_active_runs", AsyncMock())
    configuration = SimpleNamespace(configuration_id="config", owner_id="owner", current_revision=1, handoff_state="linked")
    version = SimpleNamespace(revision=1, hash="hash")
    backend = SimpleNamespace(
        db=SimpleNamespace(refresh=AsyncMock(), get=AsyncMock(return_value=None)),
        store=SimpleNamespace(current=AsyncMock(return_value=(configuration, version))),
    )
    tool, model = execution_tool(document)
    tool.update(
        operation_status="confirmed",
        is_error=False,
        content=json.dumps({"artifact": {"artifact_id": "artifact"}, "result": {"evidence": [{"kind": "setup_execution", "value": journal}]}}),
    )
    task = {
        "state": "completed",
        "input_payload": deepcopy(saved["request"]),
        "persona": "agent-task-gpt-l5-service-setup",
        "tool_grants": ["l5_setup.inspect", "l5_setup.execute"],
    }
    evidence = {"task": task, "unresolved_setup": [], "operations": [tool], "models": [model]}
    return SimpleNamespace(
        draft=draft,
        backend=backend,
        evidence=evidence,
        journal=journal,
        tool=tool,
        model=model,
        reader=reader,
        document=document,
        configuration=configuration,
        version=version,
    )


async def test_recovery_preserves_original_document_and_effect_free_journal(stopped):
    c = stopped
    before = deepcopy((c.draft.task, c.evidence))
    result = await recovery.expired_reader_proof(c.backend, c.draft, c.evidence)
    assert result["document"] == c.document
    assert result["contract"] == "l5-setup-expired-reader-before-plan-v1"
    assert result["configuration_effect"] == "not_committed"
    assert (c.draft.task, c.evidence) == before


@pytest.mark.parametrize(
    "change",
    [
        "state",
        "persona",
        "request",
        "unresolved",
        "effects",
        "pending",
        "phase",
        "error",
        "plan",
        "lease",
        "fresh_reader",
        "missing_reader",
        "tool",
        "model",
        "owner",
        "version",
        "receipt",
    ],
)
async def test_recovery_rejects_other_native_stops_or_changed_evidence(stopped, change):
    c = stopped
    if change in {"state", "persona"}:
        c.evidence["task"][change] = "other"
    elif change == "request":
        c.evidence["task"]["input_payload"] = {}
    elif change == "unresolved":
        c.evidence["unresolved_setup"] = [c.tool]
    elif change in {"effects", "pending", "phase", "error", "plan", "lease"}:
        c.journal[change] = "changed"
    elif change == "fresh_reader":
        c.reader["valid_until"] = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    elif change == "missing_reader":
        c.reader["verified"] = False
    elif change == "tool":
        c.tool["request_digest"] = "changed"
    elif change == "model":
        c.model["responses_response"]["output"][0]["call_id"] = "other"
    elif change == "owner":
        c.configuration.owner_id = "other"
    elif change == "version":
        c.version.hash = "other"
    else:
        c.backend.db.get.return_value = object()
    with pytest.raises(HTTPException):
        await recovery.expired_reader_proof(c.backend, c.draft, c.evidence)
