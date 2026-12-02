"""Real worker -> embedded Codex SDK -> fixture gateway lifecycle (no inference)."""
import hashlib
import json
import os
import shutil
import sys
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from planning_fixture import planning_output

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "modules/agent-factory/agent-worker-image"))

from tests import test_task_host  # noqa: E402
from tests.test_task_host import FakeClient, FakeHeartbeat  # noqa: E402
from lib.task_host import TaskHost  # noqa: E402

assignment_and_bootstrap = test_task_host.assignment_and_bootstrap
ENTRY = ROOT / "modules/agent-factory/codex-harness/dist/task-entry.mjs"


def harness(deadline):
    limits = {"maxTurns": 4, "maxContextBytes": 60000, "maxDurationMs": 30000}
    persona = {"schemaVersion": 1, "key": "gpt-fixture", "revision": "1", "displayName": "Fixture",
               "instructions": "Use supplied evidence and report uncertainty.", "skills": [],
               "requiredCapabilities": ["artifacts.publish"], "optionalCapabilities": [],
               "surfaces": ["task-api"], "completionPolicy": "report", "effort": "medium", "limits": limits}
    definition = json.dumps(persona, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(definition.encode()).hexdigest()
    return {"snapshot": {"definition": definition, "digest": digest, "instructions": persona["instructions"], "skillSources": "[]"},
            "policy": {"personaKey": persona["key"], "personaDigest": digest, "compatibilityClass": "codex-sdk",
                       "harnessRevision": "codex-sdk-0.155.1/adp-v1", "canonicalModel": "gpt-5-codex", "allowedEfforts": ["medium"],
                       "capabilityLayers": {key: ["artifacts.publish"] for key in ["tenant", "principal", "run", "surface", "runtime"]},
                       "limits": limits, "deadlineMs": int(datetime.fromisoformat(deadline.replace("Z", "+00:00")).timestamp() * 1000)}}


def report():
    return {"summary": "Supplied task examined; incident logs are absent.",
            "findings": [{"statement": "The task requests incident analysis.", "evidence_refs": ["instructions"]}],
            "uncertainties": ["No log evidence was supplied to establish the cause."], "recommendations": ["Supply incident logs."],
            "evidence_refs": [{"ref": "instructions", "source": "instructions"}]}


class CodexClient(FakeClient):
    def __init__(self, bootstrap, events, mode):
        super().__init__(bootstrap, events)
        self.mode = mode
        self.requests = []
        self.amended = False
        self.command_id = str(uuid.uuid4())
        self.input_pending = False
        self.input_turn_id = None
        self.staged_turn_id = None

    def has_input(self):
        return not self.amended and ((self.mode == "steer" and self.requests) or self.input_pending)

    def control(self, body):
        result = super().control(body)
        if self.has_input():
            result["pending_input_count"] = 1
        return result

    def turn(self, body):
        result = super().turn(body)
        # Match the gateway: already-composed autonomous requests leave newly
        # pending commands for an explicit input turn.
        if self.has_input() and not body.get("allow_autonomous"):
            self.amended = True
            self.input_turn_id = body["request_id"]
            result["turn"]["command_ids"] = [self.command_id]
            result["messages"] = [{"command_id": self.command_id, "text": "Also inspect the retry configuration."}]
        return result

    def report(self, body):
        result = super().report(body)
        if self.mode == "clarify" and body["event_type"] == "input.required":
            self.input_pending = True
        return result

    def model(self, body):
        self.events.append("model")
        self.requests.append(body)
        persona = self.bootstrap_response["persona"].removeprefix("agent-task-gpt-")
        output = planning_output(persona) if persona in {"architect", "product", "pm", "intent-refinement"} else report()
        if self.mode == "clarify":
            if len(self.requests) == 1:
                output["clarification"] = "Which configuration should be inspected?"
            else:
                output["artifact"]["requirements"].append({"id": "retry", "text": "Inspect retry configuration",
                    "source_refs": ["follow_up_input." + self.command_id]})
        text = json.dumps(output)
        if self.mode in {"repair", "steer_staging"} and len(self.requests) == 1:
            text = "invalid report"
        if self.mode in {"invalid", "budget"}:
            text = "invalid report"
        if self.mode == "cancel":
            self.cancel = True
        if self.mode == "unknown":
            return {"schema_version": "1.0", "task_id": self.bootstrap_response["task_id"],
                    "turn_id": body["turn_id"], "request_digest": body["request_digest"],
                    "automatic_replay_permitted": False, "operation_status": "unknown", "handoff": "unknown"}
        return {"schema_version": "1.0", "task_id": self.bootstrap_response["task_id"],
                "turn_id": body["turn_id"], "request_digest": body["request_digest"],
                "automatic_replay_permitted": False, "operation_status": "confirmed", "handoff": "confirmed",
                "content": [], "stop_reason": "completed", "responses_response": {
                    "id": "resp_fixture", "status": "completed", "output": [
                        {"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                         "phase": "final_answer", "content": [{"type": "output_text", "text": text, "annotations": []}]}],
                    "usage": {"input_tokens": 100, "output_tokens": 50}}}


@pytest.mark.parametrize("mode,expected_calls,outcome", [("success", 1, "completed"), ("repair", 2, "completed"),
                                                         ("invalid", 2, "failed"), ("cancel", 1, "cancelled"),
                                                         ("steer", 2, "completed"), ("unknown", 1, "failed"),
                                                         ("tampered", 0, "failed"), ("budget", 1, "failed"),
                                                         ("steer_staging", 3, "completed")])
def test_real_codex_task_lifecycle(tmp_path, monkeypatch, assignment_and_bootstrap, mode, expected_calls, outcome):
    node = os.environ.get("ADP_CODEX_TEST_NODE") or shutil.which("node")
    assert node, "Node >=24 and built Codex/investigator packages are required"
    assignment, envelope, bootstrap = assignment_and_bootstrap
    persona = "agent-task-gpt-fixture"
    assignment = replace(assignment, persona=persona)
    envelope["persona"] = bootstrap["persona"] = persona
    bootstrap["model_binding"].update(model_id="gpt-5-codex", transport="openai_responses")
    bootstrap["harness"] = harness(bootstrap["deadline_at"])
    if mode == "budget":
        bootstrap["harness"]["policy"]["limits"]["maxTurns"] = 1
    if mode == "tampered":
        bootstrap["harness"]["snapshot"]["instructions"] = "Unpinned instructions"
    events = []
    client = CodexClient(bootstrap, events, mode)
    if mode == "steer_staging":
        from lib.task_model_input import ModelInputTransfer, POLICY
        from lib.task_protocol import MAX_FRAME_BYTES

        bootstrap["harness"]["model_input_transport"] = POLICY
        # Exercise actual SDK normalization and multiple digest-bound frames.
        bootstrap["input"]["inputs"]["evidence"] = "Follow supplied evidence. " * 1500
        accept = ModelInputTransfer.accept

        def admit_chunk(transfer, frame):
            accept(transfer, frame)
            if len(client.requests) == 1 and frame["sequence"] == 1:
                client.input_pending = True
                client.staged_turn_id = frame["turn_id"]

        monkeypatch.setattr(ModelInputTransfer, "accept", admit_chunk)
        read = os.read
        # Force polling between a staging frame and its commit, independent
        # of OS pipe coalescing. Other process reads keep their normal bounds.
        monkeypatch.setattr("lib.task_host.os.read", lambda fd, count: read(fd, min(count, 512) if count == MAX_FRAME_BYTES + 1 else count))
        monkeypatch.setattr("lib.task_host._CONTROL_POLL_SECONDS", 0)
    monkeypatch.setattr("lib.task_host.workload_identity", lambda: {"pod_uid": str(uuid.uuid4()), "namespace": "test"})
    # Match the worker image layout outside the source tree. Dependency linkage
    # reuses the installed SDK; all application protocol imports must be packaged.
    packaged = tmp_path / "app/codex-harness"
    shutil.copytree(ENTRY.parent, packaged / "dist")
    shutil.copyfile(ENTRY.parent.parent / "package.json", packaged / "package.json")
    (packaged / "node_modules").symlink_to(ENTRY.parent.parent / "node_modules", target_is_directory=True)
    host = TaskHost(client=client, work_root=tmp_path / "work", command_resolver=lambda _: [node, str(packaged / "dist/task-entry.mjs"), "--embedded"])
    result = host.run(assignment, envelope, heartbeat=FakeHeartbeat(events), acknowledge=lambda: events.append("ack"))
    assert client.finalize_body is not None, (result, events)
    assert client.finalize_body["outcome"] == outcome, (result, events, client.finalize_body)
    assert len(client.requests) == expected_calls
    if outcome == "completed":
        assert result == 0
        assert client.finalize_body["result"]["process_exit_validated"] is True
        assert events.index("artifact") < events.index("finalize:completed") < events.index("ack")
    assert not list((tmp_path / "work").iterdir()), "Task workspace survived cleanup"
    if mode == "repair":
        assert "Previous output failed" in json.dumps(client.requests[1])
        assert client.requests[0]["turn_id"] != client.requests[1]["turn_id"]

    if mode == "steer":
        assert "Also inspect the retry configuration." in json.dumps(client.requests[1])
        assert "follow_up_input." + client.command_id in json.dumps(client.requests[1])
        assert client.requests[1]["turn_id"] == client.input_turn_id
    if mode == "steer_staging":
        assert client.input_pending and client.amended
        assert len(json.dumps(client.requests[1])) > 32768
        assert client.requests[1]["turn_id"] == client.staged_turn_id
        assert client.requests[2]["turn_id"] == client.input_turn_id != client.staged_turn_id
        assert "Also inspect the retry configuration." not in json.dumps(client.requests[1])
        assert "Also inspect the retry configuration." in json.dumps(client.requests[2])
        assert "follow_up_input." + client.command_id in json.dumps(client.requests[2])


@pytest.mark.parametrize("name,mode", [(name, "success") for name in ["architect", "product", "pm", "intent-refinement"]]
                         + [("intent-refinement", "clarify")])
def test_packaged_report_persona_with_shared_rules(tmp_path, monkeypatch, assignment_and_bootstrap, name, mode):
    import subprocess
    node = os.environ.get("ADP_CODEX_TEST_NODE") or shutil.which("node")
    package = ENTRY.parent.parent
    compiled = subprocess.run([node, str(package / "scripts/catalogue.mjs"), str(package / "personas" / f"{name}.json")],
                              check=True, capture_output=True, text=True)
    snapshot = json.loads(compiled.stdout)["snapshots"][0]
    definition = json.loads(snapshot["definition"])
    assignment, envelope, bootstrap = assignment_and_bootstrap
    persona = "agent-task-" + definition["key"]
    assignment = replace(assignment, persona=persona)
    envelope["persona"] = bootstrap["persona"] = persona
    bootstrap["model_binding"].update(model_id="openai.gpt-6-astra", transport="openai_responses")
    bootstrap["harness"] = harness(bootstrap["deadline_at"])
    bootstrap["harness"]["snapshot"] = snapshot
    bootstrap["harness"]["policy"].update(personaKey=definition["key"], personaDigest=snapshot["digest"],
        canonicalModel="openai.gpt-6-astra", allowedEfforts=[definition["effort"]])
    events = []
    client = CodexClient(bootstrap, events, mode)
    if mode == "clarify":
        monkeypatch.setattr("lib.task_host._CONTROL_POLL_SECONDS", 0.01)
    monkeypatch.setattr("lib.task_host.workload_identity", lambda: {"pod_uid": str(uuid.uuid4()), "namespace": "test"})
    packaged = tmp_path / "app/codex-harness"
    shutil.copytree(ENTRY.parent, packaged / "dist")
    shutil.copytree(ROOT / "modules/agent-factory/rules", packaged / "rules")
    shutil.copyfile(package / "package.json", packaged / "package.json")
    (packaged / "node_modules").symlink_to(package / "node_modules", target_is_directory=True)
    host = TaskHost(client=client, work_root=tmp_path / "work", command_resolver=lambda _: [node, str(packaged / "dist/task-entry.mjs"), "--embedded"])
    result = host.run(assignment, envelope, heartbeat=FakeHeartbeat(events), acknowledge=lambda: events.append("ack"))
    assert result == 0, (events, client.finalize_body)
    assert client.finalize_body["outcome"] == "completed"
    document = client.finalize_body["result"]["report"]["documents"][0]
    assert document["name"] == f"{name}.json"
    assert json.loads(document["content"])["requirements"][0]["source_refs"] == ["instructions"]
    assert len(client.requests) == (2 if mode == "clarify" else 1)
    if mode == "clarify":
        assert client.amended
        assert client.requests[1]["turn_id"] == client.input_turn_id
        assert "Also inspect the retry configuration." in json.dumps(client.requests[1])
        assert json.loads(document["content"])["requirements"][1]["source_refs"] == ["follow_up_input." + client.command_id]
    request = json.dumps(client.requests[0])
    assert f"personas/{name}.md" in request
    assert "tools/credential-access.md" in request
    assert events.index("artifact") < events.index("finalize:completed") < events.index("ack")
