"""A linked repair keeps its exact selector across the ordinary CLI workflow."""

from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.cli.test_continuum_workflow import BASE, PENDING, REVIEW, SCANNING, VALIDATED, VERIFIED, Client, clock, run, service  # noqa: F401

pytestmark = pytest.mark.usefixtures("clock")
ATTEMPT = "11111111-1111-4111-8111-111111111111"
PREDECESSOR = "tsk_22222222-2222-4222-8222-222222222222"
FLAGS = ["--expected-task-id", PREDECESSOR, "--idempotency-key", "retained-retry-key", "--wait-seconds", "0"]


def child(receipt):
    return {
        **deepcopy(receipt),
        "attempt_id": ATTEMPT,
        "attempt_number": 2,
        "predecessor_task_id": PREDECESSOR,
        "idempotency_key": "new-retained-task-key",
    }


class AttemptClient(Client):
    def __init__(self, *, statuses=None, prepared=None):
        super().__init__(statuses=[child(value) for value in statuses or [PENDING]], prepared=child(prepared or REVIEW))

    def request(self, method, path, body=None, **kwargs):
        parsed = urlsplit(path)
        if parsed.path in {BASE + "/retry", BASE + "/replan", BASE + "/ci-repair"}:
            assert not parsed.query
            self.calls.append((method, path, body, kwargs))
            return self.prepared
        if parsed.path == BASE + "/attempts":
            assert not parsed.query
            self.calls.append((method, path, body, kwargs))
            return {
                "current_attempt_id": ATTEMPT,
                "attempts": [
                    {"attempt_id": None, "task_id": PREDECESSOR, "state": "failed"},
                    {"attempt_id": ATTEMPT, "predecessor_task_id": PREDECESSOR, "state": "task_pending"},
                ],
            }
        if parsed.path.startswith(BASE + "/"):
            assert parse_qs(parsed.query) == {"attempt_id": [ATTEMPT]}
        else:
            assert not parsed.query
        result = super().request(method, parsed.path, body, **kwargs)
        self.calls[-1] = (method, path, body, kwargs)
        return child(result) if isinstance(result, dict) and "state" in result else result


def test_retry_preserves_the_returned_scope_and_submits_one_new_task():
    client = AttemptClient(prepared={**REVIEW, "auto_rescan": False})
    result = run(client, "retry", *FLAGS)
    assert result["status"] == "accepted"
    assert result["detail"]["attempt_id"] == ATTEMPT
    assert client.calls[0] == (
        "POST",
        BASE + "/retry",
        {"expected_predecessor_task_id": PREDECESSOR, "reason": "Retry repair with the retained findings and scope."},
        {"extra_headers": {"Idempotency-Key": "retained-retry-key"}},
    )
    submits = [call for call in client.calls if call[1] == "/v1/tasks"]
    assert len(submits) == 1
    assert submits[0][2] == REVIEW["task_request"]
    assert submits[0][3]["extra_headers"] == {"Idempotency-Key": "new-retained-task-key"}
    assert not any(urlsplit(path).path.endswith(("/context", "/rescan-plan", "/rescan-start", "/merge")) for _, path, _, _ in client.calls)
    assert "--attempt-id " + ATTEMPT in result["next_action"]


def test_replayed_retry_reuses_an_already_linked_task():
    client = AttemptClient(prepared=PENDING)
    result = run(client, "retry", *FLAGS)
    assert result["detail"]["task_id"] == PENDING["task_id"]
    assert not any(path == "/v1/tasks" for _, path, _, _ in client.calls)


def test_resume_keeps_attempt_on_status_and_rescan_routes():
    client = AttemptClient(statuses=[VALIDATED, SCANNING, VERIFIED], prepared=VALIDATED)
    result = run(client, "resume", "--attempt-id", ATTEMPT)
    assert result["status"] == "ok" and result["detail"]["fixed"] is True
    assert not any(path == "/v1/tasks" for _, path, _, _ in client.calls)
    assert sum(urlsplit(path).path.endswith("/rescan-start") for _, path, _, _ in client.calls) == 1


def test_attempt_status_and_history_are_read_only():
    client = AttemptClient()
    assert run(client, "attempts")["detail"]["current_attempt_id"] == ATTEMPT
    assert run(client, "status", "--attempt-id", ATTEMPT)["detail"]["attempt_id"] == ATTEMPT
    assert all(method == "GET" for method, *_ in client.calls)


@pytest.mark.parametrize("verb", ["prepare", "start"])
def test_selected_attempt_preparation_preserves_frozen_settings(verb):
    client = AttemptClient(statuses=[REVIEW], prepared=REVIEW)
    flags = ["--wait-seconds", "0"] if verb == "start" else []
    run(client, verb, "--attempt-id", ATTEMPT, *flags)
    assert not any(urlsplit(path).path.endswith("/context") for _, path, _, _ in client.calls)
    preparations = [body for _, path, body, _ in client.calls if urlsplit(path).path.endswith("/prepare")]
    assert len(preparations) == 1
    assert preparations[0]["acceptance_criteria"] == REVIEW["task_request"]["acceptance_criteria"]
    assert preparations[0]["review_constraints"] == REVIEW["review_constraints"]


@pytest.mark.parametrize("value", ["another-task", None])
def test_wrong_retry_predecessor_stops_before_task_or_artifact_upload(value):
    client = AttemptClient()
    client.prepared["predecessor_task_id"] = value
    with pytest.raises(service.common.CliError, match="Linked retry was not confirmed"):
        run(client, "retry", *FLAGS)
    assert len(client.calls) == 1


def test_invalid_attempt_is_refused_before_any_request():
    client = AttemptClient()
    with pytest.raises(service.common.CliError, match="attempt ID must be a UUID"):
        run(client, "resume", "--attempt-id", "../foreign")
    assert client.calls == []


def test_a_root_receipt_cannot_replace_the_selected_attempt():
    class WrongClient(AttemptClient):
        def request(self, method, path, body=None, **kwargs):
            result = super().request(method, path, body, **kwargs)
            result.pop("attempt_id", None)
            return result

    client = WrongClient()
    with pytest.raises(service.common.CliError, match="selected repair attempt"):
        run(client, "resume", "--attempt-id", ATTEMPT)
    assert len(client.calls) == 1 and client.calls[0][0] == "GET"


@pytest.mark.parametrize("verb", ["resume", "status", "wait"])
@pytest.mark.parametrize("condition", ["eligible", "cleanup", "foreign", "superseded", "unavailable"])
def test_failed_repair_hints_read_fresh_matching_eligibility_without_mutation(verb, condition):
    saved = {**PENDING, "task_observation": {"state": "failed"}, "retry_allowed": True}

    class EligibilityClient(AttemptClient):
        def request(self, method, path, body=None, **kwargs):
            result = super().request(method, path, body, **kwargs)
            if path == BASE + "/attempts":
                if condition == "unavailable":
                    raise service.common.CliError("Reader unavailable", "prerequisite_unavailable", 5)
                result["attempts"] = [
                    {
                        "attempt_id": ATTEMPT,
                        "task_id": "foreign" if condition == "foreign" else PENDING["task_id"],
                        "retry_allowed": condition != "cleanup",
                        "retry_blocker": {"code": "cleanup", "message": "Validation cleanup remains unconfirmed."}
                        if condition == "cleanup"
                        else None,
                    }
                ]
                if condition == "superseded":
                    result["current_attempt_id"] = "33333333-3333-4333-8333-333333333333"
            return result

    client = EligibilityClient(statuses=[saved])
    flags = ["--wait-seconds", "10"] if verb == "wait" else []
    result = run(client, verb, "--attempt-id", ATTEMPT, *flags)
    hint = result["next_action"]
    assert all(method == "GET" for method, *_ in client.calls)
    assert sum(path == BASE + "/attempts" for _, path, *_ in client.calls) == 1
    assert result["detail"]["task_id"] == PENDING["task_id"]
    if condition == "eligible":
        assert "Use remediation retry" in hint and "--expected-task-id " + PENDING["task_id"] in hint
    else:
        assert "Use remediation retry" not in hint
        assert (
            "Validation cleanup" if condition == "cleanup" else "current linked attempt" if condition == "superseded" else "current retry eligibility"
        ) in hint


@pytest.mark.parametrize("fault", [None, "missing_current", "missing_attempt", "bad_message"])
def test_original_attempt_requires_explicit_null_selectors_for_retry_guidance(fault):
    saved = {**PENDING, "task_observation": {"state": "failed"}, "retry_allowed": True}

    class OriginalClient(Client):
        def request(self, method, path, body=None, **kwargs):
            if path == BASE + "/attempts":
                self.calls.append((method, path, body, kwargs))
                item = {"attempt_id": None, "task_id": PENDING["task_id"], "retry_allowed": True, "retry_blocker": None}
                history = {"current_attempt_id": None, "attempts": [item]}
                if fault == "missing_current":
                    del history["current_attempt_id"]
                elif fault == "missing_attempt":
                    del item["attempt_id"]
                elif fault == "bad_message":
                    item.update(retry_allowed=False, retry_blocker={"code": "cleanup", "message": None})
                return history
            return super().request(method, path, body, **kwargs)

    client = OriginalClient(statuses=[saved])
    result = run(client, "status")
    assert ("Use remediation retry" in result["next_action"]) is (fault is None)
    assert result["detail"] == saved
    assert all(method == "GET" for method, *_ in client.calls)


def test_replan_uses_returned_immutable_successor_for_one_task(tmp_path):
    import json

    plan = {"expected_predecessor_task_id": PREDECESSOR, "reason": "Include sender scope", "repository_alias": "expanded"}
    source = tmp_path / "replan.json"
    source.write_text(json.dumps(plan))
    client = AttemptClient(prepared={**REVIEW, "auto_rescan": False, "attempt_kind": "replan", "scope_amendment_sha256": "a" * 64})
    result = run(client, "replan", "--input", str(source), "--idempotency-key", "replan-request-key", "--wait-seconds", "0")
    assert result["status"] == "accepted"
    assert client.calls[0] == ("POST", BASE + "/replan", plan, {"extra_headers": {"Idempotency-Key": "replan-request-key"}})
    submissions = [call for call in client.calls if call[1] == "/v1/tasks"]
    assert len(submissions) == 1 and submissions[0][2] == REVIEW["task_request"]
    assert result["detail"]["attempt_id"] == ATTEMPT


def test_ci_repair_keeps_existing_request_target_and_runs_normal_task_upload():
    client = AttemptClient(prepared={**REVIEW, "auto_rescan": False, "attempt_kind": "ci_repair"})
    result = run(client, "ci-repair", *FLAGS, "--expected-head", "b" * 40)
    assert result["status"] == "accepted"
    method, path, body, kwargs = client.calls[0]
    assert method == "POST" and path == BASE + "/ci-repair"
    assert body["expected_predecessor_task_id"] == PREDECESSOR and body["expected_head_revision"] == "b" * 40
    assert kwargs["extra_headers"]["Idempotency-Key"] == "retained-retry-key"
    assert sum(path == "/v1/tasks" for _, path, _, _ in client.calls) == 1
    assert not any(urlsplit(path).path.endswith(("/rescan-start", "/merge", "/retry")) for _, path, _, _ in client.calls)


def test_ci_repair_rejects_wrong_kind_before_task_or_artifact_upload():
    client = AttemptClient()
    with pytest.raises(service.common.CliError):
        run(client, "ci-repair", *FLAGS, "--expected-head", "b" * 40)
    assert len(client.calls) == 1
