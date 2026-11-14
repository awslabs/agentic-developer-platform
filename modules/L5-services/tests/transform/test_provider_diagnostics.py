"""Provider failure hints retain bounded categories and frame hashes, never text."""

import json
from hashlib import sha256

import pytest

from l5_services.adapters.transform.ndjson import TransformConversation
from l5_services.adapters.transform.provider_diagnostics import provider_stop, validate_provider_stop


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
