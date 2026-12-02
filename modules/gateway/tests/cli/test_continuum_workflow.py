"""Installed CLI repair workflow uses saved policy and retains Task/rescan identities."""

import importlib.util
from pathlib import Path

import pytest

CLI = Path(__file__).parents[2] / "cli"
spec = importlib.util.spec_from_file_location("continuum_workflow_cli", CLI / "adp-service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)
SCOPE = ["--product", "example-product", "--project", "example-project", "--result-id", "result", "--artifact-id", "patch", "--json"]
BASE = "/v1/products/example-product/projects/example-project/services/security/results/result/continuum-patches/patch"
CRITERIA = ["Original suite passes.\nNo skips."]
CONSTRAINTS = [" Preserve callback semantics. "]
REQUEST = {"inputs": {"repository_binding": "product-repo"}, "acceptance_criteria": CRITERIA}
REVIEW = {
    "state": "reviewed",
    "fixed": False,
    "task_request": REQUEST,
    "patch_artifact_ids": ["patch"],
    "review_constraints": CONSTRAINTS,
    "idempotency_key": "retained-task-key",
    "auto_rescan": True,
}
PENDING = {**REVIEW, "state": "task_pending", "task_id": "task"}
VALIDATED = {
    **PENDING,
    "state": "awaiting_rescan",
    "publication": {
        "provider": "github",
        "url": "https://github.com/example/app/pull/42",
        "number": 42,
        "head_revision": "a" * 40,
        "branch": "repair",
        "validation_status": "passed",
    },
}
SCANNING = {**VALIDATED, "state": "rescan_pending", "candidate_run_id": "candidate-run", "candidate_run_state": "running"}
VERIFIED = {**SCANNING, "state": "verified_in_revision", "fixed": True, "candidate_result_id": "candidate-result", "verified_revision": "a" * 40}


class Client:
    def __init__(self, statuses=None, prepared=None):
        self.calls = []
        self.statuses = list(statuses or [PENDING])
        self.prepared = prepared or REVIEW

    def request(self, method, path, body=None, **kwargs):
        self.calls.append((method, path, body, kwargs))
        if path.endswith("/context"):
            return {
                "repository_alias": "product-repo",
                "auto_rescan": True,
                "acceptance_criteria": CRITERIA,
                "review_constraints": CONSTRAINTS,
                "patch_artifact_ids": ["patch", "second"],
            }
        if path.endswith("/status"):
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if path.endswith("/attempts"):
            raise service.common.CliError("Recovery history unavailable", "prerequisite_unavailable", 5)
        if path.endswith("/prepare"):
            return self.prepared
        if path == "/v1/tasks":
            return {"task_id": "task"}
        if path.endswith("/verify"):
            return PENDING
        if path.endswith("/rescan-plan"):
            return VALIDATED
        if path.endswith("/rescan-start"):
            return SCANNING
        raise AssertionError((method, path, body))


def run(client, verb, *flags):
    args = service.parser().parse_args(["remediation", verb, *SCOPE, *flags])
    return service.execute(args, client)


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(service.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(service.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    return now


CONTINUATION = {
    "schema": "continuum-continuation/v1",
    "mode": "server",
    "operation_id": "00000000-0000-5000-8000-000000000001",
    "state": "waiting",
    "stage": "waiting_scan",
    "reason_code": None,
    "updated_at": "2030-01-01T00:00:00Z",
    "expires_at": "2030-01-02T00:00:00Z",
    "retry_at": "2030-01-01T00:00:15Z",
}


@pytest.mark.parametrize("verb", ["wait", "resume"])
@pytest.mark.parametrize("stage", ["waiting_scan", "waiting_publication", "waiting_ci"])
def test_server_continuation_observation_never_drives_scan_or_merge(clock, verb, stage):
    pending = {**VALIDATED, "delivery_mode": "auto_merge", "continuation": {**CONTINUATION, "stage": stage}}
    done = {
        **VERIFIED,
        "delivery_mode": "auto_merge",
        "merge": {"state": "merged", "merge_commit": "c" * 40},
        "continuation": {**CONTINUATION, "state": "complete", "stage": "complete", "retry_at": None},
    }
    client = Client([pending, done])
    assert run(client, verb, "--wait-seconds", "20")["status"] == "ok"
    assert client.calls and all(method == "GET" for method, _, _, _ in client.calls)


@pytest.mark.parametrize("stage", ["waiting_publication", "waiting_ci"])
def test_status_preserves_known_server_phase_without_any_mutation(stage):
    receipt = {**VALIDATED, "delivery_mode": "auto_merge", "continuation": {**CONTINUATION, "stage": stage}}
    client = Client([receipt])
    result = run(client, "status")
    assert result["detail"]["continuation"]["stage"] == stage
    assert len(client.calls) == 1 and client.calls[0][0] == "GET"


def test_unrecognized_server_phase_remains_unconfirmed():
    client = Client([{**VALIDATED, "continuation": {**CONTINUATION, "stage": "unexpected"}}])
    with pytest.raises(service.common.CliError, match="workflow status"):
        run(client, "status")
    assert len(client.calls) == 1 and client.calls[0][0] == "GET"


@pytest.mark.parametrize("changed", [None, {"schema": "unrecognized"}])
def test_server_metadata_cannot_disappear_into_legacy_cli_mutations(clock, changed):
    saved = {**VALIDATED, "continuation": CONTINUATION}
    bad = {**VALIDATED, **({"continuation": changed} if changed is not None else {})}
    client = Client([saved, bad])
    with pytest.raises(service.common.CliError, match="workflow status"):
        run(client, "resume", "--wait-seconds", "20")
    assert all(method == "GET" for method, _, _, _ in client.calls)


@pytest.mark.parametrize("state,expected", [("blocked", "failed"), ("unknown", "unknown")])
def test_stopped_server_continuation_does_not_rearm_on_resume(clock, state, expected):
    saved = {**VALIDATED, "continuation": {**CONTINUATION, "state": state, "retry_at": None}}
    client = Client([saved])
    assert run(client, "resume", "--wait-seconds", "20")["status"] == expected
    assert all(method == "GET" for method, _, _, _ in client.calls)


def test_new_task_handoff_leaves_selected_scan_to_server(clock):
    client = Client(
        [
            {**VALIDATED, "continuation": CONTINUATION},
            {**VERIFIED, "continuation": {**CONTINUATION, "state": "complete", "stage": "complete", "retry_at": None}},
        ]
    )
    request = client.request

    def server(method, path, body=None, **kw):
        result = request(method, path, body, **kw)
        return {**VALIDATED, "continuation": CONTINUATION} if path.endswith("/verify") else result

    client.request = server
    assert run(client, "start", "--wait-seconds", "20")["status"] == "ok"
    assert sum(path == "/v1/tasks" for _, path, _, _ in client.calls) == 1
    assert not any(path.endswith(("/rescan-plan", "/rescan-start", "/merge")) for _, path, _, _ in client.calls)


def test_start_without_json_uses_saved_policy_and_verifies_one_rescan(clock):
    client = Client([VALIDATED, SCANNING, VERIFIED])
    result = run(client, "start", "--include-patch", "second")
    assert result["status"] == "ok"
    assert result["detail"]["fixed"] is True
    assert result["detail"]["publication"]["url"] == "https://github.com/example/app/pull/42"
    assert [path.rsplit("/", 1)[-1] for _, path, _, _ in client.calls] == [
        "context",
        "prepare",
        "tasks",
        "verify",
        "status",
        "rescan-plan",
        "rescan-start",
        "status",
        "status",
    ]
    assert client.calls[1][2] == {
        "repository_alias": "product-repo",
        "delivery_mode": "pull_request",
        "acceptance_criteria": CRITERIA,
        "review_constraints": CONSTRAINTS,
        "patch_artifact_ids": ["patch", "second"],
        "auto_rescan": True,
        "task_board": True,
    }
    assert client.calls[2][2] == REQUEST
    assert client.calls[2][3]["extra_headers"] == {"Idempotency-Key": "retained-task-key"}
    assert [body for _, path, body, _ in client.calls if path.endswith("/rescan-start")] == [{}]


def test_resume_attaches_retained_board_before_submitting_without_reuploading_evidence(clock):
    import json
    from hashlib import sha256
    from uuid import uuid4

    evidence_id, board_id = ("art_" + str(uuid4()) for _ in range(2))
    board = json.dumps({"schema_version": "1.0", "kind": "task_board", "title": "Review selected work", "items": []})
    digest = sha256(board.encode()).hexdigest()
    waiting = {
        **REVIEW,
        "state": "awaiting_board",
        "task_board_enabled": True,
        "task_request": {**REQUEST, "artifact_ids": [evidence_id]},
        "board_upload": {"content": board, "content_length": len(board.encode()), "content_sha256": digest},
    }
    final_request = {
        **REQUEST,
        "artifact_ids": [evidence_id, board_id],
        "inputs": {**REQUEST["inputs"], "task_board": {"artifact_id": board_id, "version": 1, "content_sha256": digest}},
    }

    class BoardClient(Client):
        def request(self, method, path, body=None, **kwargs):
            if path == "/v1/task-artifacts":
                self.calls.append((method, path, body, kwargs))
                assert b'filename="task-board.json"' in body and board.encode() in body
                return {"artifact_id": board_id, "content_sha256": digest}
            if path.endswith("/prepare") and body.get("board_artifact_id"):
                self.calls.append((method, path, body, kwargs))
                assert body["artifact_ids"] == [evidence_id] and body["board_artifact_id"] == board_id
                assert body["task_board"] is True
                return {**waiting, "state": "reviewed", "task_request": final_request}
            return super().request(method, path, body, **kwargs)

    client = BoardClient([waiting], prepared=waiting)
    result = run(client, "resume", "--wait-seconds", "0")
    assert result["status"] == "accepted"
    uploads = [body for _, path, body, _ in client.calls if path == "/v1/task-artifacts"]
    assert len(uploads) == 1
    assert [body for _, path, body, _ in client.calls if path == "/v1/tasks"] == [final_request]


def test_changed_board_content_stops_before_upload_or_task_submission(clock):
    waiting = {
        **REVIEW,
        "state": "awaiting_board",
        "task_board_enabled": True,
        "board_upload": {"content": "{}", "content_length": 2, "content_sha256": "0" * 64},
    }
    client = Client([waiting], prepared=waiting)
    with pytest.raises(service.common.CliError):
        run(client, "resume", "--wait-seconds", "0")
    assert not any(path in {"/v1/task-artifacts", "/v1/tasks"} for _, path, _, _ in client.calls)


def test_status_and_wait_do_not_advance_a_previously_authorized_scan(clock):
    client = Client([VALIDATED])
    assert run(client, "status")["detail"] == VALIDATED
    assert run(client, "wait", "--wait-seconds", "2", "--poll-seconds", "1")["status"] == "pending"
    assert all(method == "GET" and path == BASE + "/status" for method, path, _, _ in client.calls)


def test_resume_reuses_existing_task_and_exact_constraints(clock):
    client = Client([VALIDATED, VERIFIED], prepared=VALIDATED)
    result = run(client, "resume")
    assert result["status"] == "ok"
    assert not any(path == "/v1/tasks" for _, path, _, _ in client.calls)
    assert client.calls[1][2] == {
        "repository_alias": "product-repo",
        "delivery_mode": "pull_request",
        "acceptance_criteria": CRITERIA,
        "review_constraints": CONSTRAINTS,
        "patch_artifact_ids": ["patch"],
        "auto_rescan": True,
    }
    assert sum(path.endswith("/rescan-start") for _, path, _, _ in client.calls) == 1


def test_unselected_rescan_finishes_with_pr_ready_and_fixed_false(clock):
    ready = {**VALIDATED, "state": "pr_ready_unverified", "auto_rescan": False}
    client = Client([ready], prepared={**REVIEW, "auto_rescan": False})
    result = run(client, "start")
    assert result["status"] == "ok" and result["detail"]["fixed"] is False
    assert "security verification pending" in service.remediation_display(ready)["progress"]
    assert not any(path.endswith(("/rescan-plan", "/rescan-start")) for _, path, _, _ in client.calls)
    client.calls.clear()
    assert run(client, "resume")["detail"] == ready
    assert [(method, path) for method, path, _, _ in client.calls] == [("GET", BASE + "/status")]


@pytest.mark.parametrize("preference", [None, False, True])
def test_new_cli_request_honors_product_default_and_resume_preserves_retained_choice(preference, clock):
    class SettingsClient(Client):
        def request(self, method, path, body=None, **kwargs):
            result = super().request(method, path, body, **kwargs)
            if path.endswith("/context"):
                result.pop("auto_rescan")
                if preference is not None:
                    result["auto_rescan"] = preference
            return result

    client = SettingsClient(prepared={**REVIEW, "auto_rescan": preference is True})
    run(client, "start", "--wait-seconds", "0")
    body = next(body for _, path, body, _ in client.calls if path.endswith("/prepare"))
    assert body["auto_rescan"] is (preference is True)
    client = SettingsClient([dict(PENDING, auto_rescan=False)], prepared=dict(PENDING, auto_rescan=False))
    run(client, "resume", "--wait-seconds", "0")
    body = next(body for _, path, body, _ in client.calls if path.endswith("/prepare"))
    assert body["auto_rescan"] is False
    assert not any(path == "/v1/tasks" or path.endswith("/rescan-start") for _, path, _, _ in client.calls)


@pytest.mark.parametrize("state,expected", [("outcome_unknown", "unknown"), ("failed", "failed"), ("blocked", "failed"), ("partial", "failed")])
def test_unknown_or_failed_candidate_never_resubmits(state, expected, clock):
    saved = {**SCANNING, "candidate_run_state": state}
    client = Client([saved])
    result = run(client, "resume")
    assert result["status"] == expected
    assert result["detail"]["fixed"] is False
    assert [(method, path) for method, path, _, _ in client.calls] == [("GET", BASE + "/status")]


def test_wait_does_not_claim_fixed_when_findings_remain(clock):
    client = Client([{**SCANNING, "state": "findings_remain", "candidate_run_state": "succeeded"}])
    result = run(client, "wait", "--wait-seconds", "10")
    assert result["status"] == "failed"
    assert result["detail"]["fixed"] is False


def test_start_detached_retains_original_task_key():
    client = Client()
    result = run(client, "start", "--wait-seconds", "0")
    assert result["status"] == "accepted"
    run(client, "start", "--wait-seconds", "0")
    tasks = [call for call in client.calls if call[1] == "/v1/tasks"]
    assert len(tasks) == 2
    assert tasks[0] == tasks[1]
    assert not any(path.endswith("/rescan-start") for _, path, _, _ in client.calls)


def test_mutation_preflight_precedes_saved_settings_or_any_write(monkeypatch):
    client = Client()
    client.last_etag = None

    def denied(*args, **kwargs):
        assert args == ("service.mutate",)
        assert kwargs["require_known"]
        raise service.common.CliError("Mutation unavailable", "capability_unavailable", 5)

    monkeypatch.setattr(service.common, "ensure_can_mutate", denied)
    with pytest.raises(service.common.CliError, match="Mutation unavailable"):
        run(client, "start")
    assert client.calls == []


def test_invalid_wait_rejected_before_start():
    client = Client()
    with pytest.raises(service.common.CliError, match="Wait must"):
        run(client, "start", "--wait-seconds", "3601")
    assert client.calls == []


def test_success_without_candidate_identity_stops_instead_of_repeating_admission(clock):
    class UncertainClient(Client):
        def request(self, method, path, body=None, **kwargs):
            result = super().request(method, path, body, **kwargs)
            return VALIDATED if path.endswith("/rescan-start") else result

    client = UncertainClient([VALIDATED])
    with pytest.raises(service.common.CliError, match="admission was not confirmed"):
        run(client, "start")
    assert sum(path.endswith("/rescan-start") for _, path, _, _ in client.calls) == 1


def test_normal_display_shows_pr_and_verification_without_patch_payload():
    display = service.remediation_display(VERIFIED)
    assert display["progress"] == "Fix verified by a complete scan"
    assert display["pull_request"] == "https://github.com/example/app/pull/42"
    assert display["validation"] == "passed"
    assert display["candidate_result_id"] == "candidate-result"
    assert "task_request" not in display


def test_expired_provider_readiness_is_refreshed_before_one_scan(clock):
    preparing = {
        **VALIDATED,
        "state": "rescan_preparing",
        "rescan_readiness": {"operation_id": "provider-check", "state": "running", "binding_id": "binding", "binding_generation": 2},
    }

    class ReadinessClient(Client):
        starts = 0

        def request(self, method, path, body=None, **kwargs):
            result = super().request(method, path, body, **kwargs)
            if path.endswith("/rescan-start"):
                self.starts += 1
                return preparing if self.starts == 1 else result
            return result

    client = ReadinessClient([VALIDATED, preparing, VERIFIED])
    assert run(client, "start")["status"] == "ok"
    assert client.starts == 2
    assert service.remediation_display(preparing)["progress"] == "Checking provider readiness for the verification scan"


@pytest.mark.parametrize("readiness", [{}, {"operation_id": "check", "state": "outcome_unknown"}, {"state": "running"}])
def test_unproven_or_unknown_readiness_cannot_repeat_scan_start(readiness, clock):
    class UnprovenClient(Client):
        def request(self, method, path, body=None, **kwargs):
            result = super().request(method, path, body, **kwargs)
            return {**VALIDATED, "state": "rescan_preparing", "rescan_readiness": readiness} if path.endswith("/rescan-start") else result

    client = UnprovenClient([VALIDATED])
    with pytest.raises(service.common.CliError, match="admission was not confirmed"):
        run(client, "start")
    assert sum(path.endswith("/rescan-start") for _, path, _, _ in client.calls) == 1


@pytest.mark.parametrize("rescan", [False, True])
def test_auto_merge_uses_one_task_and_only_the_selected_rescan(clock, rescan):
    from copy import deepcopy

    class MergeClient(Client):
        def request(self, method, path, body=None, **kwargs):
            if path.endswith("/merge"):
                self.calls.append((method, path, body, kwargs))
                assert body == {} and method == "POST"
                return {
                    **eligible,
                    "merge_verified": True,
                    "merge": {"state": "merged", "head_revision": "a" * 40, "merge_commit": "b" * 40, "reason_codes": []},
                }
            value = deepcopy(super().request(method, path, body, **kwargs))
            if path == "/v1/tasks":
                return value
            value.update(delivery_mode="auto_merge", auto_rescan=rescan)
            if not rescan and value.get("state") == "awaiting_rescan":
                value["state"] = "pr_ready_unverified"
            return value

    eligible = {
        **(VERIFIED if rescan else VALIDATED),
        "auto_rescan": rescan,
        "delivery_mode": "auto_merge",
        "state": "verified_in_revision" if rescan else "pr_ready_unverified",
    }
    client = MergeClient([VALIDATED, VERIFIED] if rescan else [eligible])
    result = run(client, "start")
    assert result["status"] == "ok" and result["detail"]["merge"]["state"] == "merged"
    assert result["detail"]["fixed"] is rescan
    paths = [p for _, p, _, _ in client.calls]
    assert paths.count("/v1/tasks") == 1 and paths.count(BASE + "/merge") == 1
    assert paths.count(BASE + "/rescan-start") == int(rescan)
    assert client.calls[1][2]["delivery_mode"] == "auto_merge"


def test_merge_command_reconciles_without_an_input_file_or_new_task():
    class MergeClient(Client):
        def request(self, method, path, body=None, **kwargs):
            assert (method, path, body) == ("POST", BASE + "/merge", {})
            return {**VALIDATED, "delivery_mode": "auto_merge", "merge": {"state": "outcome_unknown"}}

    result = run(MergeClient(), "merge")
    assert result["status"] == "unknown"


def test_read_only_wait_never_advances_auto_merge(clock):
    pending = {**VALIDATED, "auto_rescan": False, "delivery_mode": "auto_merge", "state": "pr_ready_unverified"}
    client = Client([pending])
    result = run(client, "wait", "--wait-seconds", "1", "--poll-seconds", "1")
    assert result["status"] == "pending"
    assert all(method == "GET" for method, _, _, _ in client.calls)


@pytest.mark.parametrize("verb", ["wait", "resume"])
@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_stopped_task_explains_native_stop_without_recommending_resume(verb, state, clock):
    error = {"code": "request_bound_exceeded", "message": "The Task model request exceeded its supported size limit."}
    saved = {**PENDING, "task_observation": {"state": state, **({"error": error} if state == "failed" else {})}}
    client = Client([saved])
    result = run(client, verb, "--wait-seconds", "10")
    assert result["status"] == "failed" and result["detail"] == saved
    assert "This Task has stopped" in result["next_action"]
    assert "remediation resume cannot restart it" in result["next_action"]
    assert "or use remediation resume" not in result["next_action"]
    assert [(method, path) for method, path, _, _ in client.calls] == [("GET", BASE + "/status"), ("GET", BASE + "/attempts")]
    display = service.remediation_display(saved)
    assert display["progress"] == "Repair Task " + state
    assert display.get("task_error") == (error if state == "failed" else None)
    assert display["fixed"] is False
    assert "validation" not in display and "task_request" not in display


def test_unknown_task_outcome_does_not_claim_execution_stopped(clock):
    saved = {**PENDING, "task_observation": {"state": "outcome_unknown"}}
    client = Client([saved])
    result = run(client, "wait", "--wait-seconds", "10")
    assert result["status"] == "unknown"
    assert "This Task has stopped" not in result["next_action"]
    assert all(method == "GET" for method, _, _, _ in client.calls)
