"""Expired reader evidence is refreshed against the same native selection."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.l5_setup_task_execution import current_reader


@pytest.mark.parametrize(
    "change", [None, "fresh", "missing", "gap", "unverified", "expired", "resource_arn", "telemetry_arn", "role_arn", "operations"]
)
async def test_reader_refresh_rechecks_exact_scope_without_mutations(monkeypatch, change):
    now = datetime.now(UTC)
    values = {"resource_arn": "workload", "telemetry_arn": "logs", "role_arn": "role"}
    document = {"values": values, "sources": {"resource_arn": "target"}}
    original = {**values, "verified": True, "valid_until": (now - timedelta(seconds=1)).isoformat(), "operations": [{"action": "read"}]}
    updated = {**deepcopy(original), "valid_until": (now + timedelta(minutes=5)).isoformat()}
    if change == "fresh":
        original = deepcopy(updated)
    elif change == "expired":
        updated = deepcopy(original)
    elif change == "unverified":
        updated["verified"] = False
    elif change in values or change == "operations":
        updated[change] = "other"
    observed = [{"kind": "reader_capabilities", "value": updated}]
    if change == "gap":
        observed = [{"kind": "access_gap", "value": {"code": "denied"}}]
    refresh = AsyncMock(return_value=observed)
    monkeypatch.setattr("src.l5_setup_deployment_reader.inspect_deployment", refresh)
    evidence = [] if change == "missing" else [{"kind": "reader_capabilities", "value": original}]
    before = deepcopy(evidence)
    if change in (None, "fresh"):
        assert await current_reader(None, document, evidence) == updated
    else:
        with pytest.raises(HTTPException):
            await current_reader(None, document, evidence)
    assert evidence == before
    if change in ("fresh", "missing"):
        refresh.assert_not_awaited()
    else:
        refresh.assert_awaited_once_with(None, {"kind": "reader", "target_id": "target"})
