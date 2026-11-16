"""Only a bound pre-write rejection permits a confirmed corrective tool result."""

import copy
import hashlib
import uuid
from types import SimpleNamespace

import pytest
import rfc8785

from tests.test_task_board_milestones import Client

from lib.task_host import TaskHost
from lib.task_run_client import TaskRunClient, TaskRunClientError, TaskRunClientUnavailable


class BoardClient(Client):
    def __init__(self, monkeypatch):
        super().__init__()
        monkeypatch.setenv("ADP_AGENT_CONTROL_ENDPOINT", "https://fixture.execute-api.us-east-1.amazonaws.com/internal/v1/agent")
        self.worker = TaskRunClient()
        self.worker.artifact = self.artifact
        self.worker.tool_operation = self.tool_operation
        self.host = TaskHost(client=self.worker)
        self.requests = []
        self.mutate = lambda value: value
        self.fail_board = self.fail_upload = False
        self.accept = False

    def artifact(self, body):
        self.requests.append(copy.deepcopy(body))
        if body.get("operation") == "board_update":
            if self.fail_board:
                raise self.fail_board
            if self.accept:
                return {"schema_version": "1.0", "operation": "board_update", "run": body["run"],
                        "board_revision": 8, "item_ids": ["one"], "event_cursor": body["run"]["task_id"] + ":10"}
            data = {key: copy.deepcopy(body[key]) for key in ("expected_revision", "updates")}
            for change in data["updates"]:
                for ref in change.setdefault("evidence_refs", []):
                    ref.setdefault("pointer", "")
            binding = {**body["run"], "runtime_attempt_id": self.attempt["runtime_attempt_id"],
                       "event_type": "board.item.updated", "producer_timestamp": None, "data": data}
            return self.mutate({"schema_version": "1.0", "operation": "board_update", "run": body["run"],
                               "status": "rejected", "code": "task_board_update_rejected", "operation_started": False,
                               "report_id": body["report_id"], "request_digest": hashlib.sha256(rfc8785.dumps(binding)).hexdigest(),
                               "board_revision": 7, "message": "Read the board and correct the transition in a new call."})
        if self.fail_upload:
            raise TaskRunClientUnavailable("lost result artifact response")
        return super().artifact(body)

    def call(self, frame=None):
        frame = frame or {"protocol_version": 1, "type": "tool.request", "request_id": str(uuid.uuid4()), "tool": "task_board.update",
                          "payload": {"expected_revision": 7, "updates": [
                              {"item_id": "one", "status": "validating", "activity": "Rechecking", "evidence_refs": []},
                          ]}, "model_call": {"turn_id": str(uuid.uuid4()), "call_id": str(uuid.uuid4())}}
        assignment = SimpleNamespace(task_id=self.attempt["run"]["task_id"])
        return frame, self.host._cyber(assignment, self.attempt, frame)


def test_rejection_is_artifact_backed_confirmed_error_and_duplicate_never_reexecutes(monkeypatch):
    client = BoardClient(monkeypatch)
    frame, result = client.call()
    assert result["operation_status"] == "confirmed" and result["is_error"] is True
    assert result["result"]["operation_started"] is False
    assert client.artifacts[result["artifact"]["artifact_id"]] == result["result"]
    row = client.rows[frame["model_call"]["call_id"]]
    assert row["automatic_replay_permitted"] is False and row["is_error"] is True
    count = len(client.requests)
    assert client.call(frame)[1] == result and len(client.requests) == count
    client.accept = True
    _, corrected = client.call()
    assert corrected["operation_status"] == "confirmed" and corrected["is_error"] is False
    assert corrected["result"]["board_revision"] == 8


def test_report_digest_matches_normalized_optional_evidence_defaults(monkeypatch):
    client = BoardClient(monkeypatch)
    frame, _ = client.call()
    frame["request_id"] = str(uuid.uuid4())
    frame["model_call"] = {"turn_id": str(uuid.uuid4()), "call_id": str(uuid.uuid4())}
    del frame["payload"]["updates"][0]["evidence_refs"]
    _, result = client.call(frame)
    assert result["operation_status"] == "confirmed" and result["is_error"] is True


def test_malformed_evidence_hash_is_correctable_without_stopping_host(monkeypatch):
    client = BoardClient(monkeypatch)
    frame, _ = client.call()
    frame["request_id"] = str(uuid.uuid4())
    frame["model_call"] = {"turn_id": str(uuid.uuid4()), "call_id": str(uuid.uuid4())}
    frame["payload"]["updates"][0]["evidence_refs"] = [{
        "artifact_id": "art_" + str(uuid.uuid4()), "content_sha256": "a" * 60,
    }]
    _, result = client.call(frame)
    assert result["operation_status"] == "confirmed" and result["is_error"] is True
    assert client.rows[frame["model_call"]["call_id"]]["content"] is not None
    client.accept = True
    assert client.call()[1]["operation_status"] == "confirmed"


@pytest.mark.parametrize("failure", [TaskRunClientError("task service refused operation"), TaskRunClientUnavailable("lost response")])
def test_generic_http_refusal_and_transport_uncertainty_stay_unknown(monkeypatch, failure):
    client = BoardClient(monkeypatch)
    client.fail_board = failure
    frame, result = client.call()
    assert result["operation_status"] == "unknown"
    assert client.rows[frame["model_call"]["call_id"]]["content"] is None
    assert not client.artifacts and len(client.requests) == 1


@pytest.mark.parametrize("accepted", [False, True])
def test_lost_result_artifact_after_rejection_or_commit_stays_unknown(monkeypatch, accepted):
    client = BoardClient(monkeypatch)
    client.accept, client.fail_upload = accepted, True
    _, result = client.call()
    assert result["operation_status"] == "unknown" and len(client.requests) == 2


@pytest.mark.parametrize("mutate", [
    lambda value: {**value, "run": {**value["run"], "task_id": "other"}},
    lambda value: {**value, "run": {**value["run"], "generation": True}},
    lambda value: {**value, "report_id": str(uuid.uuid4())},
    lambda value: {**value, "request_digest": "f" * 64},
    lambda value: {**value, "operation_started": 0},
    lambda value: {**value, "board_revision": True},
    lambda value: {**value, "status": "unknown"},
    lambda value: {key: item for key, item in value.items() if key != "status"},
    lambda value: {**value, "event_cursor": "pretend-committed"},
])
def test_malformed_or_foreign_rejection_is_never_published_as_safe(monkeypatch, mutate):
    client = BoardClient(monkeypatch)
    client.mutate = mutate
    _, result = client.call()
    assert result["operation_status"] == "unknown" and not client.artifacts


def test_lost_journal_ack_keeps_original_confirmed_error_without_replaying(monkeypatch):
    client = BoardClient(monkeypatch)
    settle = client.worker.tool_operation

    def lost_ack(body):
        response = settle(body)
        if body["action"] == "settle":
            raise TaskRunClientUnavailable("lost settlement acknowledgment")
        return response

    client.worker.tool_operation = lost_ack
    frame, result = client.call()
    assert result["operation_status"] == "unknown"
    row = client.rows[frame["model_call"]["call_id"]]
    assert row["operation_status"] == "confirmed" and row["is_error"] is True
    before = len(client.requests)
    _, replay = client.call(frame)
    assert replay["operation_status"] == "confirmed" and replay["is_error"] is True
    assert len(client.requests) == before
