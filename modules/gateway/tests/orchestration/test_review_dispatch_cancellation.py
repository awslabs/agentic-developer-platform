"""A launch timeout identifies its wait site without changing cancellation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.orchestration.review_cycle_dispatch import ReviewCycleServices


async def test_preparation_timeout_reports_wait_site_without_sensitive_values(caplog):
    services = ReviewCycleServices(None)
    context = SimpleNamespace(identity=SimpleNamespace(node_id="node"), execution=SimpleNamespace(id="execution"))
    services.provision = Mock()

    async def slow_budget_read(*args):
        sensitive_value = "must-not-appear-in-logs"
        try:
            await asyncio.Event().wait()
        finally:
            assert sensitive_value

    services.prepare = slow_budget_read
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(services.dispatch(context, None), timeout=0.01)

    assert "stage=prepare" in caplog.text
    assert "node=node execution=execution" in caplog.text
    assert "slow_budget_read" in caplog.text
    assert "must-not-appear-in-logs" not in caplog.text
    services.provision.assert_not_called()
