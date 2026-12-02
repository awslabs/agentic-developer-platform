"""Real PostgreSQL verifies the native feature lock across admissions and writes."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.budget.transform_budget import exposure, require_transform_budget
from tests.l5.test_transform_native_budget import (
    NOW,
    SCOPE,
    URL,
    admitted_run,
    api,
    budget,
    create_schema,
    limits,
)
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401

__all__ = ["api"]


@pytest.fixture
async def sessions(pg_url):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    await create_schema(engine)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_two_native_admissions_cannot_oversubscribe_feature_cap(sessions):
    async with sessions() as db:
        selected = limits(await budget(db), "7")
        await db.commit()

    async def submit():
        async with sessions() as db:
            try:
                await require_transform_budget(db, selected, SCOPE, NOW, AsyncMock(return_value=None))
                await admitted_run(db, amount="7")
                await db.commit()
                return "admitted"
            except HTTPException as error:
                await db.rollback()
                return error.detail["code"]

    assert sorted(await asyncio.gather(submit(), submit())) == ["admitted", "budget_exhausted"]
    async with sessions() as db:
        assert (await exposure(db, "tenant-one", "daily", NOW))["exposure_usd"] == 7


async def test_authoring_waits_for_committing_admission_then_rejects_lower_cap(api, sessions):
    client, _, _ = api
    created = await client.put(URL, json={"budget_amount_usd": "10", "reason": "Native test"}, headers={"If-None-Match": "*"})
    assert created.status_code == 200, created.text
    selected = {"max_cost": "7", "policy_ref": created.json()["policy_ref"]}
    async with sessions() as db:
        await require_transform_budget(db, selected, SCOPE, datetime.now(UTC), AsyncMock(return_value=None))
        await admitted_run(db, amount="7", admitted=datetime.now(UTC))
        writing = asyncio.create_task(
            client.put(
                URL, json={"budget_amount_usd": "5", "reason": "Cannot erase admitted exposure"}, headers={"If-Match": created.headers["etag"]}
            )
        )
        await asyncio.sleep(0.05)
        assert not writing.done()
        await db.commit()
        response = await writing
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "transform_budget_below_exposure"


async def test_simultaneous_first_authors_have_one_winner(api):
    client, _, _ = api

    async def author():
        return await client.put(URL, json={"budget_amount_usd": "10", "reason": "Native test"}, headers={"If-None-Match": "*"})

    responses = await asyncio.gather(author(), author())
    assert sorted(response.status_code for response in responses) == [200, 412]
