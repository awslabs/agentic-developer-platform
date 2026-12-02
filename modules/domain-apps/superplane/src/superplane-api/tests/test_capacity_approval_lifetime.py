"""A capacity approval must cover execution, without renewing on replay."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harness_jobs.identity import OperationRequest, ResolvedPrincipal

from app.config import settings
from app.services.operation_approvals import ApprovalService
from tests.conftest import async_session_test


@pytest.mark.parametrize("capacity", [False, True])
async def test_capacity_approval_covers_runtime_and_replay_keeps_expiry(monkeypatch, capacity):
    service = ApprovalService(async_session_test)
    principal = ResolvedPrincipal("org", "workspace", "owner", frozenset({"workspace:provision"}))
    monkeypatch.setattr(service, "_principal", AsyncMock(return_value=principal))
    monkeypatch.setattr(service.authority, "_workspace_exists", AsyncMock(return_value=True))
    monkeypatch.setattr(service.authority, "_approver_statuses", AsyncMock(return_value={
        "approver": SimpleNamespace(may_approve=True),
    }))
    monkeypatch.setattr(settings, "superplane_require_distinct_approver", True)
    parameters = {"max_resource_units": "4", "max_runtime_seconds": "7200", "max_cost_micros": "60000000"}
    if capacity:
        parameters["capacity_strategy_sha256"] = "a" * 64
    request = OperationRequest("provision", "capacity-expiry", parameters)
    before = datetime.now(UTC)
    first = await service.issue(workspace_id="workspace", request=request)
    after = datetime.now(UTC)
    expiry = first["expires_at"].replace(tzinfo=UTC)
    duration = timedelta(seconds=8100 if capacity else 900)
    assert before + duration <= expiry <= after + duration
    again = await service.issue(workspace_id="workspace", request=request)
    assert again["approval_id"] == first["approval_id"]
    assert again["expires_at"] == first["expires_at"]
    assert again["result"] == "pending"
    assert again["envelope"] == first["envelope"]
