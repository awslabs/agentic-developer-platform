"""Observations survive refusal without becoming authority or leaking inputs."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from superplane_bootstrap.progress import (
    CURRENT,
    BootstrapProgress,
    acquisition_items,
    bind,
    journal_observation,
    tracked_bootstrap,
)


def test_durable_observation_keeps_grant_counts_and_first_failed_stage():
    seconds = [0.0]
    start = datetime(2026, 1, 1, tzinfo=UTC)
    reporter = BootstrapProgress(
        clock=lambda: seconds[0], now=lambda: start + timedelta(seconds=seconds[0])
    )
    saved = []
    journal = SimpleNamespace(
        generation="a" * 64, observe_progress=lambda value: saved.append(value)
    )
    token = CURRENT.set(reporter)
    try:
        bind(journal)
        seconds[0] = 10
        reporter.advance("3.2")
        acquisition_items(["one", "two", "three"])
        observation = journal_observation(
            journal, {"one": {"phase": "granted"}, "two": {"phase": "grant_intent"}}
        )
        assert observation["steps"]["3.2"]["completed_items"] == 1
        assert observation["steps"]["3.2"]["total_items"] == 3
        seconds[0] = 45
        reporter.fail()
        reporter.advance("3.7")
        revoked = journal_observation(
            journal, {"phase": "revoked", "one": {"phase": "revoked"}}
        )
        doc = revoked
        assert doc["failed_stage"] == "3.2"
        assert doc["steps"]["3.2"]["elapsed_seconds"] == 35
        assert doc["steps"]["3.2"]["completed_items"] == 1
        assert "3.7" not in doc["steps"]
        assert doc["steps"]["3.1"]["elapsed_seconds"] == 10
        assert saved
    finally:
        CURRENT.reset(token)


def test_progress_cannot_write_another_journal_or_replace_the_failure():
    reporter = BootstrapProgress()
    original = RuntimeError("sensitive failure text must never be recorded")

    def unavailable(*args, **kwargs):
        raise original

    journal = SimpleNamespace(generation="a" * 64, observe_progress=unavailable)
    token = CURRENT.set(reporter)
    try:
        bind(journal)
        reporter.persisted = True
        reporter.fail()  # observability failure is not an execution/recovery result
        document = {"phase": "active"}
        assert journal_observation(object(), document) is None
        assert "sensitive" not in str(reporter.document())
    finally:
        CURRENT.reset(token)


def test_nested_worker_and_workspace_share_one_reporter_and_reset_after_exit():
    values = []

    @tracked_bootstrap
    def nested():
        values.append(CURRENT.get())
        raise ValueError("not public")

    @tracked_bootstrap
    def outer():
        values.append(CURRENT.get())
        nested()

    with pytest.raises(ValueError):
        outer()
    assert values[0] is values[1]
    assert CURRENT.get() is None
    assert "not public" not in str(values[0].document())


@pytest.mark.parametrize(
    "code,expected",
    [
        ("AccessDeniedException", "permission_denied"),
        ("ExpiredToken", "authentication_expired"),
        ({"unexpected": "private"}, "step_refused"),
    ],
)
def test_failure_details_use_fixed_codes_without_provider_payloads(code, expected):
    from superplane_bootstrap.progress import failure_code

    error = RuntimeError("private failure text")
    error.response = {"Error": {"Code": code, "Message": "private provider message"}}
    assert failure_code(error) == expected
