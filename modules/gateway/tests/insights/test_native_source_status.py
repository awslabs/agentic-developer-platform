from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response

from src.insights_results import status


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_native_feeds_do_not_require_repository_bindings(monkeypatch, enabled):
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    monkeypatch.setattr(status, "scoped_product", AsyncMock())
    policy = SimpleNamespace(enabled=enabled, interval_seconds=600, feeds=[
        {"feed": "adp", "mode": "adp.delivery"}, {"feed": "adp", "mode": "adp.usage"}])
    db = SimpleNamespace(get=AsyncMock(return_value=policy))
    result = await status.read_source_status("project", "product", Response(), db,
                                             SimpleNamespace(account_type="human", org_id="tenant"))
    assert db.get.await_count == 1
    assert len(result["sources"]) == 2
    for row in result["sources"]:
        assert row["state"] == ("enabled" if enabled else "disabled")
        assert row["binding_id"] is None
        assert row["source_connection_id"] == row["mode"]
        assert row["published_version"] is None
        assert row["history_coverage"] == "unknown"


@pytest.mark.asyncio
async def test_invalid_native_mode_is_not_reported_as_enabled(monkeypatch):
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    monkeypatch.setattr(status, "scoped_product", AsyncMock())
    db = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(enabled=True, interval_seconds=600,
                         feeds=[{"feed": "adp", "mode": "unknown"}])))
    with pytest.raises(HTTPException) as error:
        await status.read_source_status("project", "product", Response(), db,
                                        SimpleNamespace(account_type="human", org_id="tenant"))
    assert error.value.status_code == 503
