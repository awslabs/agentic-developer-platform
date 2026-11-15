"""A missing progress report cannot run a write/check or replay a corrected call."""

import base64
import copy
import hashlib
import json
import sys
import uuid
from pathlib import Path

import pytest
import rfc8785

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.task_codex_tools import execute_codex_tool
from lib.task_tool_artifacts import publish_tool_result


class Client:
    def __init__(self, *, board=True):
        self.attempt = {"run": {"task_id": "tsk_" + str(uuid.uuid4()), "invocation_id": str(uuid.uuid4()), "generation": 1},
                        "runtime_attempt_id": str(uuid.uuid4())}
        self.reference = {"artifact_id": "art_" + str(uuid.uuid4()), "version": 1, "content_sha256": "a" * 64}
        self.task = {**self.attempt["run"], "runtime_attempt_id": self.attempt["runtime_attempt_id"],
                     "tool_grants": ["repository.write", "repository.commit", "validation.run", "task_board.read", "task_board.update"],
                     "input_payload": {"inputs": {"task_board": self.reference} if board else {},
                                       "artifact_ids": [self.reference["artifact_id"]] if board else []}}
        self.board = {"schema_version": "1.0", "artifact_id": self.reference["artifact_id"],
                      "content_sha256": self.reference["content_sha256"], "revision": 1,
                      "items": [{"id": "one", "status": "pending"}, {"id": "two", "status": "pending"}]}
        self.rows, self.artifacts = {}, {}
        self.effects = self.reads = self.authorizations = 0
        self.page_size, self.mutate_page = 32, lambda value: value

    def tool_authorize(self, body):
        assert body["attempt"] == self.attempt
        self.authorizations += 1
        return {"schema_version": "1.0", "identity": {**self.attempt["run"], "runtime_attempt_id": self.attempt["runtime_attempt_id"]},
                "task": copy.deepcopy(self.task)}

    def artifact(self, body):
        assert body["run"] == self.attempt["run"]
        if body.get("operation") == "board_read":
            self.reads += 1
            start = body["offset"]
            end = min(start + self.page_size, len(self.board["items"]))
            page = {**copy.deepcopy(self.board), "items": copy.deepcopy(self.board["items"][start:end]),
                    "offset": start, "next_offset": end if end < len(self.board["items"]) else None}
            return {"schema_version": "1.0", "operation": "board_read", "run": body["run"], "task_board": self.mutate_page(page)}
        raw = base64.b64decode(body["content_base64"])
        digest = hashlib.sha256(raw).hexdigest()
        assert digest == body["content_sha256"]
        identifier = "art_" + str(uuid.UUID(bytes=hashlib.sha256(
            f"{body['run']['task_id']}:application/json:{digest}".encode()).digest()[:16], version=4))
        self.artifacts[identifier] = json.loads(raw)
        return {"schema_version": "1.0", "artifact_id": identifier, "content_type": "application/json",
                "content_sha256": digest, "version": 1, "expires_at": None}

    def tool_operation(self, body):
        assert body["attempt"] == self.attempt
        call = body["call_id"]
        if body["action"] == "claim":
            created = call not in self.rows
            if created:
                binding = {"turn_id": body["turn_id"], "call_id": call, "tool": body["tool"],
                           "arguments_json": rfc8785.dumps(body["arguments"]).decode(), **self.attempt["run"],
                           "runtime_attempt_id": self.attempt["runtime_attempt_id"]}
                binding.pop("task_id")
                self.rows[call] = {"schema_version": "1.0", "task_id": self.attempt["run"]["task_id"],
                    "turn_id": body["turn_id"], "call_id": call, "tool": body["tool"], "automatic_replay_permitted": False,
                    "request_digest": hashlib.sha256(rfc8785.dumps(binding)).hexdigest(), "operation_status": "pending"}
            return {"schema_version": "1.0", "action": "claim", "created": created, "receipt": copy.deepcopy(self.rows[call]),
                    **({"owner_token": str(uuid.uuid4())} if created else {})}
        self.rows[call].update(operation_status=body["status"], content=body["content"], is_error=body["is_error"])
        return {"schema_version": "1.0", "action": "settle", "receipt": copy.deepcopy(self.rows[call])}

    def call(self, tool, frame=None):
        frame = frame or {"protocol_version": 1, "type": "tool.request", "request_id": str(uuid.uuid4()), "tool": tool,
                          "payload": {}, "model_call": {"turn_id": str(uuid.uuid4()), "call_id": str(uuid.uuid4())}}
        def invoke():
            self.effects += 1
            result = {"status": "executed"}
            return {"protocol_version": 1, "type": "tool.result", "task_id": self.attempt["run"]["task_id"],
                    "request_id": frame["request_id"], "tool": tool, "operation_status": "confirmed", "result": result,
                    "artifact": publish_tool_result(self, attempt=self.attempt, result=result)}
        return frame, execute_codex_tool(self, task_id=self.attempt["run"]["task_id"], attempt=self.attempt, frame=frame, invoke=invoke)


@pytest.mark.parametrize("tool,status", [("repository.write", "in_progress"), ("repository.commit", "in_progress"), ("validation.run", "validating")])
def test_missing_milestone_is_durable_corrective_result_then_new_call_can_proceed(tool, status):
    client = Client()
    original = copy.deepcopy(client.board)
    frame, result = client.call(tool)
    assert client.effects == 0 and client.board == original
    assert result["operation_status"] == "confirmed" and result["is_error"] is True
    correction = result["result"]
    assert correction["code"] == "task_board_update_required" and correction["operation_started"] is False
    assert correction["required_status"] == status and correction["board_revision"] == 1
    assert client.artifacts[result["artifact"]["artifact_id"]] == correction
    # The agent's subsequent admitted update is visible on a fresh board read.
    client.board["revision"] = 2
    client.board["items"][0]["status"] = status
    reads = client.reads
    _, replay = client.call(tool, frame)
    assert replay == result and client.effects == 0 and client.reads == reads
    _, confirmed = client.call(tool)
    assert confirmed["operation_status"] == "confirmed" and confirmed["is_error"] is False
    assert client.effects == 1 and client.reads > reads
    assert client.board["items"][1]["status"] == "pending", "The host must not infer coverage for other items"


@pytest.mark.parametrize("tool", ["repository.write", "repository.commit", "validation.run"])
def test_non_board_tasks_keep_existing_execution(tool):
    client = Client(board=False)
    _, result = client.call(tool)
    assert result["operation_status"] == "confirmed" and result["is_error"] is False
    assert client.effects == 1 and client.reads == 0


@pytest.mark.parametrize("tool", ["repository.read", "task_artifacts.read", "task_board.read", "task_board.update", "change.create"])
def test_other_tools_do_not_acquire_progress_milestones(tool):
    client = Client()
    _, result = client.call(tool)
    assert result["operation_status"] == "confirmed" and client.effects == 1
    assert client.reads == client.authorizations == 0


def test_validation_needs_its_own_explicit_milestone_and_full_paginated_snapshot():
    client = Client()
    client.page_size = 1
    client.board["items"][1]["status"] = "in_progress"
    _, write = client.call("repository.write")
    assert write["is_error"] is False and client.effects == 1 and client.reads == 2
    _, check = client.call("validation.run")
    assert check["is_error"] is True and client.effects == 1
    client.board["revision"] += 1
    client.board["items"][1]["status"] = "validating"
    _, check = client.call("validation.run")
    assert check["is_error"] is False and client.effects == 2


@pytest.mark.parametrize("mutation", [
    lambda page: {**page, "artifact_id": "art_" + str(uuid.uuid4())},
    lambda page: {**page, "revision": True},
    lambda page: {**page, "next_offset": 0},
    lambda page: {**page, "items": [{"id": "one", "status": "invented"}]},
    lambda page: {**page, "items": []},
])
def test_unconfirmed_board_never_runs_an_operation(mutation):
    client = Client()
    client.board["items"][0]["status"] = "in_progress"
    client.mutate_page = mutation
    _, result = client.call("repository.write")
    assert result["operation_status"] == "unknown" and client.effects == 0


def test_mixed_revision_pages_are_not_accepted():
    client = Client()
    client.page_size = 1
    client.board["items"][0]["status"] = "in_progress"
    client.mutate_page = lambda page: {**page, "revision": 1 + page["offset"]}
    _, result = client.call("repository.write")
    assert result["operation_status"] == "unknown" and client.effects == 0
