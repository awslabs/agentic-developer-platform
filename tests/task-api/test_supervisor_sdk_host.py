"""Packaged Claude supervisor through the real Task host, including finalization.

Run after building the investigator and standard supervisor SDK packages. Model
and engine responses are fixtures; the process, SDK, IPC and host are real.
"""
import dataclasses
import hashlib
from pathlib import Path
import shutil
import sys
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "modules/agent-factory/agent-worker-image"
sys.path.insert(0, str(WORKER / "tests"))
import test_task_host  # noqa: E402 — worker fixtures live outside Python packages
from test_task_host import FakeClient, FakeHeartbeat  # noqa: E402
from lib.task_host import TaskHost  # noqa: E402

assignment_and_bootstrap = test_task_host.assignment_and_bootstrap


@pytest.mark.parametrize("inspect_and_steer", [False, True])
def test_packaged_supervisor_finalizes_after_durable_progress(tmp_path, monkeypatch, assignment_and_bootstrap, inspect_and_steer):
    entry = ROOT / "modules/agent-factory/task-agents/cyber/dist/index.js"
    assert entry.is_file(), "Build the standard supervisor SDK package before this integration test"
    node_binary = shutil.which("node")
    assert node_binary, "The pinned Node runtime is required"
    assignment, envelope, bootstrap = assignment_and_bootstrap
    assignment = dataclasses.replace(assignment, persona="agent-task-flow-supervisor")
    bootstrap["persona"] = assignment.persona
    bootstrap["tool_grants"] = ["flow_supervisor.inspect", "flow_supervisor.steer"]
    node_id = str(uuid4())
    bootstrap["input"]["inputs"] = {"supervisor_check_id": str(uuid4()), "flow": {
        "flow_id": str(uuid4()), "nodes": [{"node_id": node_id, "state": "running", "attempt": 1, "run_id": "worker-run"}]}}
    events, models, operations = [], [], []
    client = FakeClient(bootstrap, events)
    report = {"summary": "Guidance queued; delivery remains unverified." if inspect_and_steer else "No active work requires guidance.",
              "uncertainties": ["No worker delivery has been verified."]}
    steps = ([
        ("inspect", {"kind": "node", "node_id": node_id}),
        ("steer", {"node_id": node_id, "run_id": "worker-run", "expected_attempt": 1,
                   "reason": "Keep the change small", "instruction": "Use the README and retain your checkpoint", "context": "Scope remains documentation"}),
    ] if inspect_and_steer else []) + [("submit_report", report)]

    def model(body):
        name, payload = steps[len(models)]
        models.append(name)
        return {"schema_version": "1.0", "task_id": assignment.task_id, "turn_id": body["turn_id"],
                "request_digest": body["request_digest"], "automatic_replay_permitted": False,
                "operation_status": "confirmed", "handoff": "confirmed", "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "toolu_" + str(len(models)), "name": "mcp__supervisor__" + name, "input": payload}],
                "usage": {"input_tokens": 100, "output_tokens": 50}}

    def operation(name, body):
        operations.append(name)
        return {"schema_version": "1.0", "task_id": assignment.task_id, "operation_id": body["operation_id"],
                "operation_status": "confirmed", "result": {"status": "observed" if name.endswith(".inspect") else "queued"},
                "artifact": {"artifact_id": "art_" + str(uuid4()), "version": 1, "content_sha256": hashlib.sha256(b"{}").hexdigest(),
                             "content_type": "application/json", "byte_length": 2}}

    client.model, client.tool = model, operation
    client.cyber = lambda *_: pytest.fail("Supervisor must not use the Cyber service")
    monkeypatch.setattr("lib.task_host.workload_identity", lambda: {"pod_uid": str(uuid4()), "namespace": "test"})
    host = TaskHost(client=client, work_root=tmp_path / "work",
                    command_resolver=lambda _: [node_binary, str(entry), "--embedded", "--supervisor"])
    host.run(assignment, envelope, heartbeat=FakeHeartbeat(events), acknowledge=lambda: events.append("ack"))
    assert client.finalize_body["outcome"] == "completed", client.finalize_body
    assert models == [name for name, _ in steps]
    assert operations == (["flow_supervisor.inspect", "flow_supervisor.steer"] if inspect_and_steer else [])
    progress = [event for event in events if event.startswith("report:")]
    assert len(set(progress)) >= 2
    assert all(events.index(event) < events.index("finalize:completed") < events.index("ack") for event in progress)
