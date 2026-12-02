"""Both PR delivery paths and retries register their artifact before reporting success."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.mark.parametrize("path", ["self_created", "entrypoint_created", "existing_pr"])
@pytest.mark.parametrize("persona", ["developer", "reviewer"])
def test_delivery_and_retry_register_pr(path, persona, monkeypatch):
    import entrypoint

    def run(cmd, **_kwargs):
        stdout = ""
        if cmd[:2] == ["git", "log"] and path != "self_created":
            stdout = "code.py"
        if cmd[:3] == ["gh", "pr", "list"] and path == "existing_pr":
            stdout = "5293"
        return MagicMock(stdout=stdout, returncode=0)

    monkeypatch.setattr(entrypoint, "run_cmd", run)
    monkeypatch.setattr(entrypoint, "_find_open_pr", lambda *_: "5293")
    monkeypatch.setattr(entrypoint, "_branch_changes_are_transcript_only", lambda *_: False)
    monkeypatch.setattr(entrypoint, "_read_result_metadata", lambda: None)
    monkeypatch.setattr(entrypoint, "_register_authored_draft", lambda *_: "")
    monkeypatch.setattr(entrypoint, "_ensure_pr_body_marker", MagicMock())
    monkeypatch.setattr(entrypoint, "_write_outbound_correlation", MagicMock())
    monkeypatch.setattr(entrypoint, "prepend_correlation_marker", lambda body: body)
    monkeypatch.setattr(entrypoint, "update_invocation_status", MagicMock())
    comment = MagicMock()
    monkeypatch.setattr(entrypoint, "_post_comment", comment)
    binding = MagicMock(return_value="registered-artifact")
    monkeypatch.setattr(entrypoint, "pr_binding_note", binding)
    for _ in range(2):
        assert entrypoint._handle_success("aws-e/adp", 5301, "agent/issue-5301", persona, "run", "arrival") == 0
        binding.assert_called_with(repo="aws-e/adp", pr_number="5293", reviewer_artifact=persona == "reviewer")
        assert "registered-artifact" in comment.call_args.args[4]
    assert binding.call_count == 2


@pytest.mark.parametrize("path", ["self_created", "entrypoint_created"])
def test_unacknowledged_handoff_keeps_delivered_work_pending(path, monkeypatch):
    import entrypoint

    def run(cmd, **kwargs):
        stdout = "code.py" if path == "entrypoint_created" and cmd[:2] == ["git", "log"] else ""
        return MagicMock(stdout=stdout, returncode=0)

    monkeypatch.setattr(entrypoint, "run_cmd", run)
    monkeypatch.setattr(entrypoint, "_find_open_pr", lambda *_: "" if path == "no_pr" else "5293")
    monkeypatch.setattr(entrypoint, "_branch_changes_are_transcript_only", lambda *_: False)
    monkeypatch.setattr(entrypoint, "_read_result_metadata", lambda: None)
    monkeypatch.setattr(entrypoint, "_register_authored_draft", lambda *_: "")
    monkeypatch.setattr(entrypoint, "_ensure_pr_body_marker", MagicMock())
    monkeypatch.setattr(entrypoint, "_write_outbound_correlation", MagicMock())
    monkeypatch.setattr(entrypoint, "prepend_correlation_marker", lambda body: body)
    status = MagicMock()
    monkeypatch.setattr(entrypoint, "update_invocation_status", status)
    monkeypatch.setattr(entrypoint, "_post_comment", MagicMock())
    monkeypatch.setattr(entrypoint, "pr_binding_note", lambda **_: "pending")
    monkeypatch.setattr(entrypoint, "pr_handoff_pending", lambda: True)
    code = entrypoint._handle_success("aws-e/adp", 5301, "agent/issue-5301", "developer", "run", "arrival")
    assert code == entrypoint.AGENT_EXIT_RETRYABLE
    assert not entrypoint._should_ack_message(code)
    assert status.call_args.args[2] == "failed"
    assert all(call.args[2] not in {"complete", "in_progress"} for call in status.call_args_list)


@pytest.mark.parametrize("persona", ["developer", "agent-codex-developer"])
def test_pushed_checkpoint_without_required_pr_fails_without_review_handoff(persona, monkeypatch):
    """A clean, pushed checkpoint is unfinished development, not a PR-report retry."""
    import entrypoint

    commands = MagicMock(return_value=MagicMock(stdout="", returncode=0))
    monkeypatch.setattr(entrypoint, "run_cmd", commands)
    monkeypatch.setattr(entrypoint.run_report, "assigned_pull_request", lambda *_: None)
    monkeypatch.setattr(entrypoint, "_find_open_pr", lambda *_: "")
    monkeypatch.setattr(entrypoint, "_read_result_metadata", lambda: {
        "outcome_comment_url": "https://github.com/aws-e/adp/issues/9725#issuecomment-42",
    })
    monkeypatch.setattr(entrypoint, "_register_authored_draft", lambda *_: "")
    monkeypatch.setattr(entrypoint, "_register_authored_amendment", lambda *_: "")
    monkeypatch.setattr(entrypoint, "pr_binding_note", lambda **_: "pr_candidate_missing")
    monkeypatch.setattr(entrypoint, "pr_handoff_pending", lambda: True)
    handoff, comment, status = MagicMock(return_value="recorded handoff"), MagicMock(), MagicMock()
    monkeypatch.setattr(entrypoint, "delivery_handoff_note", handoff)
    monkeypatch.setattr(entrypoint, "_post_comment", comment)
    monkeypatch.setattr(entrypoint, "update_invocation_status", status)

    code = entrypoint._handle_success("aws-e/adp", 9725, "agent/issue-9725", persona, "run", "arrival")

    assert code == 1
    assert entrypoint._should_ack_message(code)
    handoff.assert_not_called()
    assert status.call_args.args[2] == "failed"
    assert comment.call_args.args[3] == "failed"
    assert "agent/issue-9725" in comment.call_args.args[4]
    assert "pr_candidate_missing" in comment.call_args.args[4]
    assert "issuecomment-42" in comment.call_args.args[4]
    assert not any(call.args[0][:2] in (["git", "push"], ["git", "commit"])
                   or call.args[0][:3] == ["gh", "pr", "create"] for call in commands.call_args_list)
