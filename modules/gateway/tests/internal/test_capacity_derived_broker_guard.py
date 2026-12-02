"""Native issue allocations cannot silently enter human broker/recovery paths."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.internal import domain_operation_approval, domain_operation_dispatch


@pytest.mark.asyncio
async def test_derived_approval_refuses_before_human_row_or_identity_lookup():
    connection = AsyncMock()
    with pytest.raises(HTTPException, match="original issue execution") as error:
        await domain_operation_approval.current_approval(connection, {"approved_by": "strategy-delegation:child"}, None)
    assert error.value.status_code == 403
    connection.fetchrow.assert_not_called()


@pytest.mark.asyncio
async def test_derived_recovery_refuses_before_dispatch_or_cognito(monkeypatch):
    @asynccontextmanager
    async def transaction():
        yield

    connection = SimpleNamespace(transaction=transaction, fetchrow=AsyncMock())

    @asynccontextmanager
    async def connect(binding):
        yield connection

    monkeypatch.setattr(domain_operation_dispatch, "operation_connect", connect)
    monkeypatch.setattr(
        domain_operation_dispatch,
        "paid_operation",
        AsyncMock(return_value={"approved_by": "strategy-delegation:child"}),
    )
    # Recovery skips current_approval in paid_operation, so guard it separately.
    with pytest.raises(HTTPException, match="original issue execution") as error:
        await domain_operation_dispatch.dispatch(
            SimpleNamespace(org_id="org", current_identity_enforced=True),
            SimpleNamespace(mode="recovery", operation_id="child"),
            None,
        )
    assert error.value.status_code == 403
    assert connection.fetchrow.await_count == 1  # Original row lock only.
