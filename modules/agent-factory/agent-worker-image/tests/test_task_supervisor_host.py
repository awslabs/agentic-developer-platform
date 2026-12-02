"""Supervisor SDK IPC uses the authenticated host; unrelated tools stay denied."""
import dataclasses
import hashlib
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_task_host
from test_task_host import FakeClient, FakeHeartbeat, child_script
from lib.task_host import TaskHost

assignment_and_bootstrap = test_task_host.assignment_and_bootstrap


@pytest.mark.parametrize("tool,expected,reject_first", [("flow_supervisor.inspect", "completed", False),
    ("flow_supervisor.inspect", "completed", True), ("cyber.triage", "failed", False), ("repository.write", "failed", False)])
def test_supervisor_host_tool_boundary(tmp_path, monkeypatch, assignment_and_bootstrap, tool, expected, reject_first):
    assignment, envelope, bootstrap = assignment_and_bootstrap
    assignment = dataclasses.replace(assignment, persona="agent-task-flow-supervisor")
    bootstrap["persona"] = assignment.persona
    bootstrap["tool_grants"] = ["flow_supervisor.inspect"]
    events = []
    client = FakeClient(bootstrap, events)
    calls = []

    def operation(name, body):
        calls.append((name, body))
        if reject_first and len(calls) == 1:
            return {"schema_version": "1.0", "task_id": assignment.task_id, "operation_id": body["operation_id"],
                    "operation_status": "rejected", "error_code": "supervisor_engine_busy", "result": {"status": "refused"}}
        return {"schema_version": "1.0", "task_id": assignment.task_id, "operation_id": body["operation_id"],
                "operation_status": "confirmed", "result": {"status": "observed"},
                "artifact": {"artifact_id": "art_fixture", "version": 1, "content_sha256": hashlib.sha256(b"{}").hexdigest(),
                             "content_type": "application/json", "byte_length": 2}}

    client.tool = operation
    client.cyber = lambda *_: pytest.fail("Supervisor must not use the Cyber service or its cleanup endpoint")
    script = child_script(tmp_path)
    source = script.read_text()
    a, b = source.index("try:\n"), source.index("task_id = ")
    source = source[:a] + "assert os.environ['ADP_TASK_NETWORK'] == 'host-mediated-sdk'\nassert start['tool_grants'] == ['flow_supervisor.inspect']\n" + source[b:]
    index = source.index("report = {'summary'")
    source = source[:index] + f"""
request = base('tool.request'); request.update(tool={tool!r}, payload={{'kind':'flow'}}); send(request)
reply = json.loads(sys.stdin.readline())
assert reply['type'] == 'tool.result' and reply['request_id'] == request['request_id']
if {reject_first!r}:
    assert reply['operation_status'] == 'rejected' and reply['error_code'] == 'supervisor_engine_busy'
    assert 'artifact' not in reply
    request = base('tool.request'); request.update(tool={tool!r}, payload={{'kind':'flow'}}); send(request)
    reply = json.loads(sys.stdin.readline())
assert reply['operation_status'] == 'confirmed'
""" + source[index:]
    script.write_text(source)
    monkeypatch.setattr("lib.task_host.workload_identity", lambda: {"pod_uid": str(uuid.uuid4()), "namespace": "test"})
    host = TaskHost(client=client, work_root=tmp_path / "work", command_resolver=lambda _: [sys.executable, str(script)])
    host.run(assignment, envelope, heartbeat=FakeHeartbeat(events), acknowledge=lambda: events.append("ack"))
    assert client.finalize_body["outcome"] == expected
    assert len(calls) == ((2 if reject_first else 1) if expected == "completed" else 0)
    if calls:
        assert calls[0][1]["attempt"]["run"]["task_id"] == assignment.task_id
