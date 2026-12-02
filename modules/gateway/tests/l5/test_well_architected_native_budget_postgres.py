"""PostgreSQL verifies the WA scope lock against admission and policy writes."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.budget.well_architected_budget import exposure, require_well_architected_budget
from tests.l5.test_well_architected_native_budget import NOW, SCOPE, URL, admitted_run, api, budget, create_schema, limits
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401

__all__ = ["api"]


@pytest.fixture
async def sessions(pg_url):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    await create_schema(engine)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_concurrent_wa_reviews_cannot_oversubscribe_feature_cap(sessions):
    async with sessions() as db:
        selected = limits(await budget(db), "7")
        await db.commit()

    async def submit():
        async with sessions() as db:
            try:
                await require_well_architected_budget(db, selected, SCOPE, NOW, AsyncMock(return_value=None))
                await admitted_run(db, amount="7")
                await db.commit()
                return "admitted"
            except HTTPException as error:
                await db.rollback()
                return error.detail["code"]

    assert sorted(await asyncio.gather(submit(), submit())) == ["admitted", "budget_exhausted"]
    async with sessions() as db:
        assert (await exposure(db, SCOPE, "daily", NOW))["exposure_usd"] == 7


async def test_policy_write_waits_for_reservation_then_refuses_lower_cap(api, sessions):
    client, _, _ = api
    created = await client.put(URL, json={"budget_amount_usd": "10", "reason": "Native test"}, headers={"If-None-Match": "*"})
    assert created.status_code == 200, created.text
    selected = {"max_cost": "7", "policy_ref": created.json()["policy_ref"]}
    async with sessions() as db:
        await require_well_architected_budget(db, selected, SCOPE, datetime.now(UTC), AsyncMock(return_value=None))
        await admitted_run(db, amount="7", admitted=datetime.now(UTC))
        writing = asyncio.create_task(
            client.put(URL, json={"budget_amount_usd": "5", "reason": "Cannot erase exposure"}, headers={"If-Match": created.headers["etag"]})
        )
        await asyncio.sleep(0.05)
        assert not writing.done()
        await db.commit()
        response = await writing
    assert response.status_code == 409 and response.json()["detail"]["code"] == "well_architected_budget_below_exposure"


async def test_first_policy_authors_share_one_scope_lock(api):
    client, _, _ = api

    async def author():
        return await client.put(URL, json={"budget_amount_usd": "10", "reason": "Native test"}, headers={"If-None-Match": "*"})

    assert sorted(response.status_code for response in await asyncio.gather(author(), author())) == [200, 412]
