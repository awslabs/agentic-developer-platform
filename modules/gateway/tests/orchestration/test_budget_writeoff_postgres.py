"""Real transaction boundaries for durable owner estimates and concurrent retries."""

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.orchestration import budget_writeoff as w
from src.orchestration.models import OrchestrationDecision
from tests.migrations.conftest_postgres import pg_head_url, pg_server, to_async_url  # noqa: F401
from tests.orchestration.test_budget_writeoff import (  # noqa: F401
    candidate,
    preview,
    project_observation,
    related,
    test_expired_related_counter_disappears_after_authorization_without_recreation,
    test_project_and_flow_estimates_replay_after_sql_interruption,
    test_redis_success_sql_interruption_replays_durable_authorization,
)
from tests.orchestration.test_shared_budget import budget, shared  # noqa: F401


@pytest.fixture
async def session(pg_head_url):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_head_url))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.info["factory"] = factory
        yield db
    await engine.dispose()


async def test_concurrent_accepts_retain_one_estimate_and_one_audit_pair(candidate):  # noqa: F811
    b = candidate
    project = await project_observation(b)
    await preview(b)
    flow_id = b.s.flow.id
    await b.s.session.commit()

    async def apply():
        async with b.s.session.info["factory"]() as db:
            return await w.accept_writeoff(db, flow_id=flow_id, actor=b.actor, request=b.request)

    results = await asyncio.wait_for(asyncio.gather(apply(), apply()), timeout=10)
    assert sum(result["created"] for result in results) == 1
    rows = list(await b.s.session.scalars(select(OrchestrationDecision).where(OrchestrationDecision.kind.in_([w.AUTHORIZED, w.SETTLED]))))
    assert len(rows) == 2
    assert (await b.s.store.snapshot(b.s.target)).total_usd == 30
    assert (await b.s.store.snapshot(project)).total_usd == 17
