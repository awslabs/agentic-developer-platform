"""Native setup waiting preserves one operation and its actual stopping gates."""
from copy import deepcopy

import pytest

from lib.task_run_client import TaskRunClientError
from lib.task_setup_execution import run_setup


DOCUMENT = {"values": {"resource_arn": "selected"}}
BODY = {"schema_version": "1.0", "attempt": {"run": {"task_id": "task"}},
        "operation_id": "original", "operation": "execute", "payload": {"action": "run", "document": DOCUMENT}}


class Client:
    _binding = {"persona": "agent-task-gpt-l5-service-setup"}
    _deadline = 300

    def __init__(self, journal=None):
        self.journal = deepcopy(journal or {"phase": "discovering"})
        self.calls, self.progress = [], []
        self.timeouts = []
        self.pending = 0
        self.cancel = False
        self.now = 0

    def control(self, body):
        return {"schema_version": "1.0", "task_id": "task", "attempt_valid": True,
                "cancel_requested": self.cancel, "pending_input_count": self.pending}

    def report(self, body):
        self.progress.append(body)
        return {"schema_version": "1.0", "report_id": body["report_id"], "sequence": len(self.progress)}

    def _post(self, route, body, **kwargs):
        assert route == "l5-setup-operation" and kwargs["run_bound"] is True
        assert 0 < kwargs["setup_timeout"] <= 90
        self.timeouts.append(kwargs["setup_timeout"])
        action = body["payload"]["action"]
        self.calls.append(action)
        if action == "plan":
            self.journal.update(phase="configuring", plan={"document": deepcopy(DOCUMENT)})
        if action == "advance":
            self.journal.update(phase="ready", run_id="retained-run", result_id="retained-result")
        if action == "stop":
            self.journal.update(stopped=True, error={"code": "setup_instructions_changed_after_plan", "retryable": False})
        return {"evidence": [{"id": "setup_execution", "kind": "setup_execution", "value": deepcopy(self.journal)}]}

    def run(self):
        return run_setup(self, deepcopy(BODY), clock=lambda: self.now, sleep=lambda seconds: setattr(self, "now", self.now + seconds))


def test_native_run_streams_and_verifies_without_a_model_poll_or_second_plan():
    client = Client()
    result = client.run()
    assert result["evidence"][0]["value"]["result_id"] == "retained-result"
    assert client.calls == ["status", "plan", "advance"]
    assert len(client.progress) == 2
    client.calls.clear()
    assert client.run() == result
    assert client.calls == ["status"]


@pytest.mark.parametrize("journal", [
    {"phase": "testing", "stopped": True},
    {"phase": "testing", "error": {"code": "budget_exceeded", "retryable": False}},
    {"phase": "authorizing", "error": {"code": "AccessDenied", "retryable": False}},
])
def test_native_gates_never_restart_or_rewrite_the_setup(journal):
    client = Client(journal)
    assert client.run()["evidence"][0]["value"] == journal
    assert client.calls == ["status"]


def test_followup_stops_frozen_execution_and_cancellation_permits_no_mutation():
    client = Client({"phase": "verifying", "plan": {"document": DOCUMENT}})
    client.pending = 1
    assert client.run()["evidence"][0]["value"]["stopped"]
    assert client.calls == ["stop"]
    client = Client()
    client.cancel = True
    with pytest.raises(TaskRunClientError, match="authority"):
        client.run()
    assert client.calls == []


def test_unconfirmed_operation_is_not_retried():
    client = Client()
    post = client._post
    def fail(route, body, **kwargs):
        if body["payload"]["action"] == "advance":
            client.calls.append("advance")
            raise TaskRunClientError("receipt lost")
        return post(route, body, **kwargs)
    client._post = fail
    with pytest.raises(TaskRunClientError, match="receipt lost"):
        client.run()
    assert client.calls == ["status", "plan", "advance"]


def test_wait_returns_pending_with_same_plan_and_never_crosses_host_time_bound():
    client = Client({"phase": "verifying", "plan": {"document": DOCUMENT}, "run_id": "original"})
    post = client._post
    def waiting(route, body, **kwargs):
        if body["payload"]["action"] == "advance":
            client.calls.append("advance")
            return {"evidence": [{"kind": "setup_execution", "value": deepcopy(client.journal)}]}
        return post(route, body, **kwargs)
    client._post = waiting
    journal = client.run()["evidence"][0]["value"]
    assert journal["pending"] and journal["run_id"] == "original"
    assert client.now == 65 and "plan" not in client.calls
    assert len(client.progress) == 1


def test_changed_document_cannot_replan_retained_work():
    client = Client({"phase": "configuring", "plan": {"document": {"values": {"resource_arn": "different"}}}})
    with pytest.raises(TaskRunClientError, match="differs"):
        client.run()
    assert client.calls == ["status"]


def test_invalid_document_returns_correction_without_starting_or_freezing_execution():
    client = Client()
    post = client._post
    def reject_document(route, body, **kwargs):
        if body["payload"]["action"] == "plan":
            client.calls.append("plan")
            return {"evidence": [{"kind": "setup_document_validation", "value": {"valid": False, "changes_made": False}}]}
        return post(route, body, **kwargs)
    client._post = reject_document
    assert client.run()["evidence"][0]["value"]["valid"] is False
    assert client.journal == {"phase": "discovering"}
    assert client.calls == ["status", "plan"]
    # A corrected confirmed tool call can now plan; this is not a gate bypass.
    client._post = post
    assert client.run()["evidence"][0]["value"]["phase"] == "ready"


def test_configuration_can_complete_after_generic_http_timeout_without_replay():
    client = Client({"phase": "configuring", "plan": {"document": DOCUMENT}})
    post = client._post

    def slow_configuration(route, body, **kwargs):
        if body["payload"]["action"] == "advance":
            # Live setup includes multiple sequential AWS readiness reads.
            assert kwargs["setup_timeout"] > 36.231
            client.now += 36.231
        return post(route, body, **kwargs)

    client._post = slow_configuration
    assert client.run()["evidence"][0]["value"]["phase"] == "ready"
    assert client.calls == ["status", "advance"]


def test_slow_confirmed_phase_leaves_headroom_for_tool_receipt_and_next_call():
    client = Client({"phase": "configuring", "plan": {"document": DOCUMENT}})
    post = client._post

    def slow_configuration(route, body, **kwargs):
        result = post(route, body, **kwargs)
        if body["payload"]["action"] == "advance":
            assert kwargs["setup_timeout"] == 60
            client.now += 55
            result["evidence"][0]["value"].update(phase="authorizing", effects={"configuration": {"revision": 2}})
        return result

    client._post = slow_configuration
    result = client.run()["evidence"][0]["value"]
    assert result["phase"] == "authorizing" and result["pending"]
    assert result["effects"]["configuration"]["revision"] == 2
    assert client.calls == ["status", "advance"]
    assert client.now < 180
