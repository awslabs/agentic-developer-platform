"""Provider failure hints retain bounded categories and frame hashes, never text."""

import json
import signal
import sys
from hashlib import sha256

import pytest

from l5_services.adapters.transform.ndjson import TransformConversation
from l5_services.adapters.transform import provider_runner
from l5_services.adapters.transform.provider_diagnostics import (
    CHILD_OUTCOMES_SCHEMA, provider_stop, validate_local_child_outcomes, validate_provider_stop,
)


@pytest.mark.parametrize(("message", "category"), [
    ("start_session failed: Authentication failed. Please check your AWS credentials", "authentication"),
    ("start_session failed: Authentication failed: AccessDeniedException", "access_denied"),
    ("start_session failed: Authentication failed: getaddrinfo ENOTFOUND private.example", "network"),
    ("start_session failed: Authentication failed: ETIMEDOUT", "timeout"),
    ("start_session failed: Authentication failed: ValidationException: bad field", "request_validation"),
    ("a private error we have never seen", "unknown"),
])
def test_error_categories_are_hints_without_raw_messages(message, category):
    event = {"type": "error", "message": message, "secret": "private-secret"}
    raw = json.dumps(event).encode()
    diagnostic = provider_stop(event, raw, session_observed=False)
    assert validate_provider_stop(diagnostic) == {"schema": "transform-provider-stop/v1", "event_type": "error",
        "category": category, "session_observed": False, "frame_sha256": sha256(raw).hexdigest()}
    assert message not in json.dumps(diagnostic) and "private-secret" not in json.dumps(diagnostic)


@pytest.mark.parametrize("kind", ["error", "input_required"])
def test_pre_session_terminal_frame_is_retained_without_invented_native_identity(tmp_path, kind):
    intent = {"read_paths": ["src"], "write_paths": ["src"], "excluded_paths": [".git"],
              "attempt_token": "a" * 64, "input_hash": "b" * 64}
    conversation = TransformConversation(intent, workspace=tmp_path, agent_minutes=1)
    # Noncanonical spacing proves the hash identifies original frame bytes.
    raw = json.dumps({"type": kind, "message": "private-secret", "reason": "private-prompt"}, indent=None).encode()
    assert conversation.feed(raw + b"\n") == []
    assert conversation.finished and conversation.readback() is None
    diagnostic = conversation.stop_diagnostic
    assert diagnostic["frame_sha256"] == sha256(raw).hexdigest()
    assert diagnostic["category"] == ("unknown" if kind == "error" else "input_required")
    assert conversation.capability_trace()["frames"] == [{"type": "provider_stop", **diagnostic}]
    assert "private-" not in json.dumps(conversation.capability_trace())
    assert conversation.continuations == []


@pytest.mark.parametrize("change", [{"category": "private-text"}, {"message": "private-text"},
    {"frame_sha256": "not-a-digest"}, {"session_observed": 1}, {"event_type": "completed"}])
def test_invalid_diagnostics_fail_closed(change):
    diagnostic = provider_stop({"type": "error"}, b"{}", session_observed=False)
    with pytest.raises(ValueError, match="diagnostic is invalid"):
        validate_provider_stop({**diagnostic, **change})


@pytest.mark.parametrize(("handling", "returncode"), [
    ("default", -signal.SIGTERM), ("graceful", 0), ("ignore", -signal.SIGKILL),
])
def test_local_child_cleanup_result_never_invents_remote_outcome(monkeypatch, tmp_path, handling, returncode):
    script = tmp_path / "synthetic-provider.py"
    script.write_text('''
import json, signal, sys, time
request = json.loads(sys.stdin.readline())
assert request['type'] == 'start_session'
if HANDLING == 'graceful': signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if HANDLING == 'ignore': signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(json.dumps({'type': 'error', 'message': 'private-provider-message'}), flush=True)
time.sleep(30)
'''.replace("HANDLING", repr(handling)))
    intent = {"attempt_token": "a" * 64, "input_hash": "b" * 64, "read_paths": ["src"],
        "write_paths": ["src"], "excluded_paths": [".git"],
        "provider_job": {"session_request": {"type": "start_session", "params": {"agentMinutesLimit": "1"}},
                         "active_deadline_seconds": 5}}
    conversation = TransformConversation(intent, workspace=tmp_path, agent_minutes=1)
    monkeypatch.setattr(provider_runner, "restrict_provider", lambda *args: None)
    children = []
    assert provider_runner.run_session(intent, conversation, interpreter=sys.executable, executable=str(script),
        workspace=tmp_path, home=tmp_path, environment={"AWS_REGION": "us-east-1"},
        allowed_writes=["src"], baseline_commit="c" * 40, child_outcomes=children) is None
    value = {"schema": CHILD_OUTCOMES_SCHEMA, "children": children}
    assert validate_local_child_outcomes(value) == {"schema": CHILD_OUTCOMES_SCHEMA, "children": [{
        "returncode_before_cleanup": None, "returncode_after_cleanup": returncode,
        "checkpoint_sigterm_sent": False, "cleanup_sigterm_sent": True,
        "cleanup_sigkill_sent": handling == "ignore"}]}
    assert conversation.finished and conversation.readback() is None and conversation.continuations == []
    assert "private-provider-message" not in json.dumps(value)


@pytest.mark.parametrize("change", [
    {"returncode_before_cleanup": True}, {"returncode_after_cleanup": False},
    {"returncode_before_cleanup": 0}, {"returncode_after_cleanup": None},
    {"returncode_after_cleanup": -65}, {"returncode_after_cleanup": 256},
    {"returncode_after_cleanup": "private-text"}, {"cleanup_sigterm_sent": 1},
    {"checkpoint_sigterm_sent": None}, {"cleanup_sigkill_sent": "private-text"}, {"message": "private-text"},
])
def test_child_diagnostic_rejects_unbounded_or_contradictory_values(change):
    child = {"returncode_before_cleanup": None, "returncode_after_cleanup": -15,
        "checkpoint_sigterm_sent": False, "cleanup_sigterm_sent": True, "cleanup_sigkill_sent": False}
    with pytest.raises(ValueError, match="local child diagnostic is invalid"):
        validate_local_child_outcomes({"schema": CHILD_OUTCOMES_SCHEMA, "children": [{**child, **change}]})


@pytest.mark.parametrize("value", [None, {}, {"schema": CHILD_OUTCOMES_SCHEMA, "children": []},
    {"schema": CHILD_OUTCOMES_SCHEMA, "children": [{}, {}, {}]},
    {"schema": CHILD_OUTCOMES_SCHEMA, "children": [None]},
    {"schema": CHILD_OUTCOMES_SCHEMA, "children": "private-text"}])
def test_child_diagnostic_requires_one_or_two_bounded_records(value):
    with pytest.raises(ValueError, match="local child diagnostic is invalid"):
        validate_local_child_outcomes(value)
