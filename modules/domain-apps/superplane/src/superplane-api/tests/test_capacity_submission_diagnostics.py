"""Cancelled HTTP requests retain safe diagnostics for the joined submission."""

import asyncio
from datetime import UTC, datetime, timedelta
import logging

import pytest

from app.services.capacity_submission import complete_submission


class PrivateFailure(Exception):
    def __str__(self):
        raise AssertionError("The private exception must never be formatted")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failure", "success", "deadline"])
async def test_cancelled_request_logs_only_code_metadata(caplog, outcome):
    started, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    attempts = 0
    private_value = "secret-provider-token-must-not-be-logged"

    async def submission():
        nonlocal attempts
        attempts += 1
        try:
            started.set()
            await release.wait()
            if outcome == "failure":
                raise PrivateFailure(private_value)
            return "saved"
        finally:
            stopped.set()

    caplog.set_level(logging.ERROR, logger="app.services.capacity_submission")
    task = asyncio.create_task(
        complete_submission(
            submission,
            deadline=datetime.now(UTC)
            + timedelta(seconds=0.1 if outcome == "deadline" else 10),
        )
    )
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not stopped.is_set()
    task.cancel()  # A repeated response/shutdown cancellation still cannot detach it.
    if outcome != "deadline":
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert attempts == 1 and stopped.is_set()
    records = [
        r for r in caplog.records if r.name == "app.services.capacity_submission"
    ]
    if outcome == "success":
        assert records == []
    else:
        assert len(records) == 1
        record = records[0]
        expected = "PrivateFailure" if outcome == "failure" else "TimeoutError"
        assert "exception_type=" + expected in record.getMessage()
        assert record.exc_info is None and record.stack_info is None
        assert "capacity_submission.py:" in record.getMessage()
        if outcome == "failure":
            assert (
                "test_capacity_submission_diagnostics.py:submission:"
                in record.getMessage()
            )
        assert private_value not in caplog.text
        assert private_value not in repr(record.__dict__)
        assert __file__ not in record.getMessage()
