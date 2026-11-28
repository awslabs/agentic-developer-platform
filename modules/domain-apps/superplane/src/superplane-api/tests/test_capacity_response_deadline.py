"""Healthy execution must finish beyond the former HTTP response cutoff."""

import asyncio

import pytest
from fastapi import HTTPException

from app.routers.proxy import direct_capacity_response
from app.services import direct_execution


async def test_slow_original_observation_finishes_without_http_cutoff(monkeypatch):
    async def execute(*args):
        await asyncio.sleep(25.1)
        return {"observed": True}

    monkeypatch.setattr(direct_execution, "execute", execute)
    assert await direct_capacity_response(None, None, None, None, None) == {
        "observed": True
    }


async def test_native_deadline_failure_still_reports_original_operation(monkeypatch):
    async def execute(*args):
        raise TimeoutError("original execution deadline expired")

    monkeypatch.setattr(direct_execution, "execute", execute)
    with pytest.raises(HTTPException) as failure:
        await direct_capacity_response(None, None, None, None, None)
    assert failure.value.status_code == 503
    assert "original operation" in failure.value.detail
