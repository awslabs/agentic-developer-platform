"""Packaged native SDK uses the pinned DevOps skill and typed setup functions."""

# ruff: noqa: F401, F811
import base64
import hashlib
import json
import os
import shutil
import uuid
from dataclasses import replace
from copy import deepcopy

import pytest

from test_task_codex_host import ROOT, ENTRY, CodexClient, FakeHeartbeat, TaskHost, harness, assignment_and_bootstrap
from tests.test_task_board_milestones import Client as ToolJournal


@pytest.mark.parametrize("mode", ["success", "continuation", "large_history", "document_correction", "inspection_correction", "tampered_skill", "unknown", "security_threat", "security_code", "security_continuum"])
def test_native_setup_skill_through_worker_and_official_sdk(tmp_path, monkeypatch, assignment_and_bootstrap, mode):
    node = os.environ.get("ADP_CODEX_TEST_NODE") or shutil.which("node")
    catalogue = json.loads((ROOT / "modules/gateway/src/agentauth/codex-task-catalogue.json").read_text())
    snapshot = next(s for s in catalogue["snapshots"] if json.loads(s["definition"])["key"] == "gpt-l5-service-setup")
    tools = [t for t in catalogue["tools"] if t["permission"].startswith("l5_setup.")]
    assignment, envelope, bootstrap = assignment_and_bootstrap
    persona = "agent-task-gpt-l5-service-setup"
    assignment = replace(assignment, persona=persona)
    envelope["persona"] = bootstrap["persona"] = persona
    bootstrap["model_binding"].update(model_id="openai.gpt-6-astra", transport="openai_responses")
    bootstrap["harness"] = harness(bootstrap["deadline_at"])
    bootstrap["harness"].update(snapshot=snapshot, tools=tools)
    bootstrap["harness"]["policy"].update(personaKey="gpt-l5-service-setup", personaDigest=snapshot["digest"], canonicalModel="openai.gpt-6-astra")
    for layer in bootstrap["harness"]["policy"]["capabilityLayers"].values():
        layer.extend(["setup.inspect", "setup.execute"])
    bootstrap["harness"]["policy"]["limits"].update(maxTurns=8, maxDurationMs=120000)
    bootstrap["tool_grants"] = [t["permission"] for t in tools]
    values = {"binding_id": "space", "workload_kind": "lambda", "resource_arn": "workload", "telemetry_arn": "logs", "reader_mode": "managed"}
    context = {"schema_version": "l5.setup-autofill.v1", "context_id": "prepared", "capability": "investigation", "current_values": {},
               "evidence": [{"id": "repository", "kind": "repository", "value": {"branch": "main", "head_revision": "a" * 40}},
                            {"id": "selected", "kind": "investigation_target", "value": values}],
               "discovery": {"version": 2}, "execution": {"mode": "configure_and_test", "expires_at": bootstrap["deadline_at"]}}
    bootstrap["input"]["inputs"] = {"l5_setup": context}
    document = {key: context[key] for key in ("schema_version", "context_id", "capability")}
    document.update(values=values, sources={k: "selected" for k in values}, notes=[])
    calls = [("l5_setup.inspect", {"kind": "repository_file", "path": "infra/workload.tf"}),
             *[("l5_setup.inspect", {"kind": kind, "target_id": "selected"}) for kind in ("deployment", "alarms", "reader")],
             ("l5_setup.execute", {"action": "run", "document": document})]
    security = mode.startswith("security_")
    if security:
        capability = {"security_threat": "threat_model", "security_code": "code_review", "security_continuum": "vulnerability_remediation"}[mode]
        context.update(service_id="security", capability=capability, discovery={"version": 3}, selection={"repository_binding_id": "repo"})
        context.pop("execution")
        values = {"connection_id": "aws", "region": "us-east-1", "source_id": "source"}
        source = {"source_id": "source", "repository_binding_id": "repo", "reference": {"record_type": "document" if capability == "threat_model" else "repository_commit"}}
        context["evidence"] = [context["evidence"][0], {"id": "target", "kind": "security_target", "value": {"connection_id": "aws", "region": "us-east-1"}},
                               {"id": "source", "kind": "security_source", "value": source}]
        sources = {"connection_id": "target", "region": "target", "source_id": "source"}
        if capability != "threat_model":
            values.update(branch="main", head_revision="a" * 40)
            sources.update(branch="repository", head_revision="repository")
        if capability == "vulnerability_remediation":
            integration = {"integration_id": "b" * 32, "integration_created_at": "2026-11-24T00:00:00Z", "source_bucket": "example-source-bucket"}
            context["evidence"].append({"id": "integration", "kind": "continuum_integration", "value": integration})
            values.update(integration)
            sources.update({k: "integration" for k in integration})
        document.update(capability=capability, values=values, sources=sources)
        tools = [t for t in tools if t["permission"] == "l5_setup.inspect"]
        bootstrap["harness"]["tools"] = tools
        bootstrap["tool_grants"] = ["l5_setup.inspect"]
        for layer in bootstrap["harness"]["policy"]["capabilityLayers"].values():
            layer.remove("setup.execute")
        calls = [("l5_setup.inspect", {"kind": "repository_file", "path": "src/app.py"}),
                 ("l5_setup.inspect", {"kind": "security_configuration"})]
    if mode == "continuation":
        context["continuation"] = {"contract": "l5.setup-continuation.v1", "prior_task_id": "tsk_10000000-0000-4000-8000-000000000001",
                                   "phase": "configuring", "document": deepcopy(document),
                                   "completed_reads": [deepcopy(arguments) for _, arguments in calls[:-1]]}
        calls = calls[-1:]
    if mode == "document_correction":
        invalid = deepcopy(document)
        invalid["sources"] = {key: [value] for key, value in document["sources"].items()}
        calls.insert(-1, ("l5_setup.execute", {"action": "run", "document": invalid}))
    if mode == "inspection_correction":
        calls.insert(-1, ("l5_setup.inspect", {"kind": "investigation_target", "target_id": "selected"}))
    supplied = b"Keep this supplied setup evidence inline."
    if mode == "large_history":
        from lib.task_model_input import POLICY

        bootstrap["harness"]["model_input_transport"] = POLICY
        bootstrap["harness"]["policy"]["limits"]["maxTurns"] = bootstrap["limits"]["max_turns"] = 32
        calls[:0] = [("l5_setup.inspect", {"kind": "repository_file", "path": f"infra/service-{i}.tf"}) for i in range(14)]
        ref = {"artifact_id": "art_" + str(uuid.uuid4()), "version": 1, "content_sha256": hashlib.sha256(supplied).hexdigest()}
        bootstrap["input"]["artifacts"] = [{**ref, "content_type": "text/plain"}]
        envelope["input_ref"]["artifact_refs"] = [ref]
        assignment = replace(assignment, artifact_refs=(ref,))

    class SetupClient(CodexClient):
        tool_operation = ToolJournal.tool_operation

        def __init__(self):
            super().__init__(bootstrap, [], mode)
            self.rows, self.invoked, self.evidence, self.applied = {}, [], [], 0

        def attempt(self, body):
            self.attempt = {"run": {key: body[key] for key in ("task_id", "invocation_id", "generation")}, "runtime_attempt_id": body["runtime_attempt_id"]}
            return super().attempt(body)

        def artifact(self, body):
            if body.get("operation") == "read":
                assert body["artifact_id"] == ref["artifact_id"]
                return {**body, "content_type": "text/plain", "content_sha256": ref["content_sha256"],
                        "byte_length": len(supplied), "content_base64": base64.b64encode(supplied).decode()}
            return super().artifact(body)

        def model(self, body):
            response = super().model(body)
            if mode == "unknown":
                return response
            output = response["responses_response"]["output"]
            index = len(self.requests) - 1
            if index < len(calls):
                permission, arguments = calls[index]
                name = next(t["definition"]["name"] for t in tools if t["permission"] == permission)
                output[:] = [{"id": "fc_" + str(index), "type": "function_call", "call_id": "call_" + str(index), "namespace": "mcp__adp",
                              "name": name, "arguments": json.dumps(arguments), "status": "completed"}]
            else:
                output[0]["content"][0]["text"] = json.dumps(document)
            return response

        def tool(self, name, body):
            self.invoked.append((name, body["payload"]))
            assert (name, body["payload"]) == calls[len(self.invoked) - 1]
            result = {"evidence": [{"id": "observed-" + str(len(self.invoked)), "kind": body["payload"].get("kind"), "value": {"complete": True}}]}
            if mode == "inspection_correction" and body["payload"].get("kind") == "investigation_target":
                assert self.applied == 0
                result = {"evidence": [{"id": "setup_inspection_validation", "kind": "setup_inspection_validation", "value": {
                    "valid": False, "code": "setup_inspection_values_invalid", "reads_performed": False, "changes_made": False}}]}
            if mode == "large_history" and name == "l5_setup.inspect":
                content = f"inspection-{len(self.invoked)}:" + "e" * 4000 + ":complete-evidence-tail"
                self.evidence.append(content)
                result["evidence"][0]["value"]["content"] = content
            if name == "l5_setup.execute":
                if body["payload"]["document"] != document:
                    assert mode == "document_correction" and self.applied == 0
                    result = {"evidence": [{"id": "setup_document_validation", "kind": "setup_document_validation", "value": {
                        "valid": False, "code": "setup_execution_values_invalid", "changes_made": False}}]}
                else:
                    self.applied += 1
                    result = {"evidence": [{"id": "setup_execution", "kind": "setup_execution", "value": {
                        "phase": "ready", "plan": {"document": document}, "run_id": "same-run", "result_id": "verified-result"}}]}
            from lib.task_tool_artifacts import publish_tool_result
            return {"schema_version": "1.0", "task_id": bootstrap["task_id"], "operation_id": body["operation_id"],
                    "operation_status": "confirmed", "result": result, "artifact": publish_tool_result(self, attempt=body["attempt"], result=result)}

    if mode == "tampered_skill":
        bootstrap["harness"]["snapshot"] = {**snapshot, "skillSources": "[]"}
    client = SetupClient()
    monkeypatch.setattr("lib.task_host.workload_identity", lambda: {"pod_uid": str(uuid.uuid4()), "namespace": "test"})
    packaged = tmp_path / "app/codex-harness"
    shutil.copytree(ENTRY.parent, packaged / "dist")
    shutil.copytree(ROOT / "modules/agent-factory/rules", packaged / "rules")
    shutil.copyfile(ENTRY.parent.parent / "package.json", packaged / "package.json")
    (packaged / "node_modules").symlink_to(ENTRY.parent.parent / "node_modules", target_is_directory=True)
    host = TaskHost(client=client, work_root=tmp_path / "work", command_resolver=lambda _: [node, str(packaged / "dist/task-entry.mjs"), "--embedded"])
    result = host.run(assignment, envelope, heartbeat=FakeHeartbeat(client.events), acknowledge=lambda: client.events.append("ack"))
    assert client.finalize_body is not None, (result, client.events)
    if not security and mode not in {"success", "continuation", "large_history", "document_correction", "inspection_correction"}:
        assert client.finalize_body["outcome"] == "failed"
        assert len(client.requests) == (1 if mode == "unknown" else 0)
        assert not client.invoked
        return
    assert result == 0, (client.events, client.finalize_body)
    assert client.invoked == calls
    assert client.applied == (0 if security else 1)
    assert len(client.requests) == len(calls) + 1
    report = client.finalize_body["result"]["report"]
    assert json.loads(report["documents"][0]["content"]) == document
    if security:
        assert len(report["documents"]) == 1
        assert "Setup values are available" in report["summary"]
        assert "AWS Security / Continuum setup" in json.dumps(client.requests[0])
        assert all(name == "l5_setup.inspect" for name, _ in client.invoked)
    else:
        assert json.loads(report["documents"][1]["content"])["result_id"] == "verified-result"
        assert "ready" in report["summary"]
    request = json.dumps(client.requests[0])
    assert "AWS DevOps Agent setup" in request and "personas/l5-service-setup.md" in request
    assert "Begin by reading the admitted Task board" not in request
    if mode == "continuation":
        assert "Continue the saved configuration phase" in request
        assert len(client.invoked) == 1 and client.invoked[0][0] == "l5_setup.execute"
    if mode == "document_correction":
        # The same SDK run receives the original invalid call and its confirmed
        # no-effect correction before requesting the corrected candidate.
        corrected_request = json.dumps(client.requests[-2])
        assert "setup_document_validation" in corrected_request
        assert "changes_made" in corrected_request
        assert client.requests[-2]["attempt"]["run"]["task_id"] == bootstrap["task_id"]
    if mode == "inspection_correction":
        corrected_request = json.dumps(client.requests[-2])
        assert "setup_inspection_validation" in corrected_request
        assert "reads_performed" in corrected_request
        assert client.requests[-2]["attempt"]["run"]["task_id"] == bootstrap["task_id"]
    if mode == "large_history":
        import rfc8785

        final = client.requests[-1]
        complete = rfc8785.dumps(final["responses_request"])
        assert len(complete) > 63 * 1024
        assert final["model_input_transport"] == {"version": 1, "byte_length": len(complete), "content_sha256": hashlib.sha256(complete).hexdigest()}
        assert all(content in complete.decode() for content in client.evidence)
        assert "Keep this supplied setup evidence inline." in complete.decode()
        assert "task_board.read" not in complete.decode()
    assert all(row["operation_status"] == "confirmed" for row in client.rows.values())
    assert not list((tmp_path / "work").iterdir())
