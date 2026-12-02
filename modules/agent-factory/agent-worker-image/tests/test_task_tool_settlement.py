"""Lost receipt responses never require repeating a completed tool effect."""

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.task_run_client import TaskRunClientError, TaskRunClientUnavailable
from tests.test_task_board_milestones import Client


@pytest.mark.parametrize("tool", ["l5_setup.inspect", "repository.write"])
@pytest.mark.parametrize("committed", [False, True])
def test_retry_exact_settlement_before_or_after_lost_ack(monkeypatch, tool, committed):
    client = Client(board=False)
    original = client.tool_operation
    settlements, delays = [], []
    monkeypatch.setattr("lib.task_codex_tools.time.sleep", delays.append)

    def interrupted(body):
        if body["action"] == "settle":
            settlements.append(copy.deepcopy(body))
            if len(settlements) <= 2:
                if committed:
                    original(body)
                raise TaskRunClientUnavailable("receipt response interrupted")
        return original(body)

    client.tool_operation = interrupted
    frame, result = client.call(tool)
    assert result["operation_status"] == "confirmed"
    assert client.effects == 1 and len(client.artifacts) == 1
    assert len(settlements) == 3 and settlements[0] == settlements[1] == settlements[2]
    assert delays == [1, 2]
    assert client.rows[frame["model_call"]["call_id"]]["content"] == result["content"]


@pytest.mark.parametrize("fault", ["unavailable", "authority", "changed_receipt"])
def test_failed_settlement_stays_unknown_without_repeating_effect(monkeypatch, fault):
    client = Client(board=False)
    original = client.tool_operation
    settlements, delays = [], []
    monkeypatch.setattr("lib.task_codex_tools.time.sleep", delays.append)

    def refused(body):
        if body["action"] == "settle":
            settlements.append(copy.deepcopy(body))
            if fault == "unavailable":
                raise TaskRunClientUnavailable("receipt response unavailable")
            if fault == "authority":
                raise TaskRunClientError("current attempt refused")
            result = original(body)
            result["receipt"]["request_digest"] = "f" * 64
            return result
        return original(body)

    client.tool_operation = refused
    _, result = client.call("l5_setup.inspect")
    assert result["operation_status"] == "unknown"
    assert client.effects == 1 and len(client.artifacts) == 1
    assert len(settlements) == (3 if fault == "unavailable" else 1)
    assert delays == ([1, 2] if fault == "unavailable" else [])
    assert all(body == settlements[0] for body in settlements)


def test_transport_failure_during_claim_never_executes():
    client = Client(board=False)
    calls = []

    def unavailable(body):
        calls.append(body)
        raise TaskRunClientUnavailable("claim response interrupted")

    client.tool_operation = unavailable
    with pytest.raises(TaskRunClientUnavailable):
        client.call("l5_setup.inspect")
    assert len(calls) == 1 and calls[0]["action"] == "claim"
    assert client.effects == 0 and client.artifacts == {}


def test_artifact_upload_failure_is_not_replayed():
    client = Client(board=False)
    uploads = []

    def unavailable(body):
        uploads.append(body)
        raise TaskRunClientUnavailable("artifact response interrupted")

    client.artifact = unavailable
    frame, result = client.call("l5_setup.inspect")
    assert result["operation_status"] == "unknown"
    assert client.effects == 1 and len(uploads) == 1
    assert client.rows[frame["model_call"]["call_id"]]["operation_status"] == "unknown"
