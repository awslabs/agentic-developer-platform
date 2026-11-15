"""Known202 provider work uses exact bounded polls and current host control."""

import copy
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lib.task_run_client import TaskRunClient, TaskRunClientError, TaskRunClientUnavailable


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("ADP_AGENT_CONTROL_ENDPOINT", "https://fixture.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent")
    now = [datetime(2026, 11, 15, tzinfo=UTC).timestamp()]
    client = TaskRunClient(clock=lambda: now[0])
    client._deadline = now[0] + 600
    client._repository_binding = {"alias": "app", "binding": {"repository": "org/repo"}}
    attempt = {"run": {"task_id": "task-1", "invocation_id": "invocation-1", "generation": 1}, "runtime_attempt_id": "attempt-1"}
    body = {"schema_version": "1.0", "attempt": attempt}
    pending = {"schema_version": "1.0", "operation_status": "pending", "operation": "repository-source", "operation_id": "a" * 64,
               "attempt": attempt, "repository_binding": copy.deepcopy(client._repository_binding),
               "deadline_at": datetime.fromtimestamp(now[0] + 120, UTC).isoformat(), "retry_after_seconds": 2}
    client.control = Mock(return_value={"schema_version": "1.0", "task_id": "task-1", "attempt_valid": True, "cancel_requested": False})

    def wait(seconds):
        now[0] += seconds
        return False

    monkeypatch.setattr(client.validation_stop_event, "wait", wait)
    return client, now, body, pending


def test_long_source_preparation_uses_short_exact_polls(provider, monkeypatch):
    client, now, body, pending = provider
    started = now[0]
    chunks = {"commit": "b" * 40}
    post = Mock(side_effect=[copy.deepcopy(pending) for _ in range(20)] + [chunks])
    monkeypatch.setattr(client, "_post", post)
    assert client.repository_source(body) == chunks
    assert now[0] - started == 40 > client._timeout
    assert post.call_count == 21 and all(call.args == ("repository-source", body) for call in post.call_args_list)
    assert client.control.call_count == 42


@pytest.mark.parametrize("change", [
    {"operation": "other"}, {"attempt": {"run": {"task_id": "foreign"}}}, {"operation_id": "b" * 64},
    {"extra": True}, {"repository_binding": {"alias": "other"}}, {"retry_after_seconds": 0},
    {"retry_after_seconds": True}, {"deadline_at": "2027-01-01T00:00:00Z"},
])
def test_pending_identity_contract_or_operation_cannot_change(provider, monkeypatch, change):
    client, _, body, pending = provider
    monkeypatch.setattr(client, "_post", Mock(side_effect=[pending, {**pending, **change}]))
    with pytest.raises(TaskRunClientError):
        client.repository_source(body)


def test_fixed_deadline_ends_polling(provider, monkeypatch):
    client, now, body, pending = provider
    pending["deadline_at"] = datetime.fromtimestamp(now[0] + 3, UTC).isoformat()
    post = Mock(return_value=pending)
    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(TaskRunClientError, match="deadline elapsed"):
        client.repository_source(body)
    assert post.call_count == 2


def test_lost_initial_publication_response_never_blindly_replays(provider, monkeypatch):
    client, _, body, _ = provider
    post = Mock(side_effect=TaskRunClientUnavailable("lost response"))
    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(TaskRunClientUnavailable):
        client.repository_publication(body)
    assert post.call_count == 1


def test_cancellation_stops_before_provider_request(provider, monkeypatch):
    client, _, body, _ = provider
    client.control.return_value["cancel_requested"] = True
    post = Mock()
    monkeypatch.setattr(client, "_post", post)
    with pytest.raises(TaskRunClientError, match="no longer authorized"):
        client.repository_source(body)
    post.assert_not_called()


def test_successful_finalize_polls_after_validation_cleanup_without_stopping_itself(provider, monkeypatch):
    client, _, body, pending = provider
    body["outcome"] = "completed"
    pending["operation"] = "finalize"
    executor = Mock()
    executor.recover.return_value = True
    monkeypatch.setattr(client, "_hosted_validation", lambda: executor)
    final = {"schema_version": "1.0", "task_id": "task-1", "status": "completed"}
    post = Mock(side_effect=[pending, final])
    monkeypatch.setattr(client, "_post", post)
    assert client.finalize(body) == final
    executor.recover.assert_called_once()
    assert not client._stopping and not client.validation_stop_event.is_set()
    assert client.control.call_count == 3  # No tool/control start after terminal200.


def test_source_start_reserves_original_credential_window(provider, monkeypatch):
    client, now, body, _ = provider
    client._bootstrap_body = {"task_id": "task-1"}
    client._credential_expiry = now[0] + 100
    bootstrap = Mock()
    monkeypatch.setattr(client, "_bootstrap", bootstrap)
    monkeypatch.setattr(client, "_post", Mock(return_value={"commit": "b" * 40}))
    client.repository_source(body)
    bootstrap.assert_called_once_with(client._bootstrap_body, renewal=True)
