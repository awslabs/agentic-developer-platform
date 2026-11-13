"""Concurrent request claims exercise PostgreSQL row locks, not SQLite emulation."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from l5_services.models.security_remediation import SecurityRemediation
from sqlalchemy import ForeignKeyConstraint, MetaData
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.l5_security_remediation_merge import Journal
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from tests.products.test_l5_security_remediation_merge import PLAN, RECEIPT


@pytest.mark.integration
async def test_twelve_concurrent_requests_claim_only_one_merge_and_cannot_erase_it(pg_url):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    # Exercise the actual receipt table's PK, JSONB and locks in an isolated DB.
    # Its unrelated result-parent FK is omitted so this test requires no provider run.
    table = SecurityRemediation.__table__.to_metadata(MetaData())
    for constraint in list(table.constraints):
        if isinstance(constraint, ForeignKeyConstraint):
            table.constraints.remove(constraint)
    async with engine.begin() as conn:
        await conn.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    run = SimpleNamespace(tenant_id="tenant")
    async with sessions() as db:
        db.add(
            SecurityRemediation(
                tenant_id="tenant",
                result_id="result",
                artifact_id="patch",
                actor_id="owner",
                receipt={**deepcopy(RECEIPT), "merge_workflow": {"plan": deepcopy(PLAN)}},
                updated_at=datetime.now(UTC),
            )
        )
        await db.commit()
    ready, release = 0, asyncio.Event()

    async def contender(index):
        nonlocal ready
        async with sessions() as db:
            journal = Journal(SimpleNamespace(db=db, actor=SimpleNamespace(user_id="owner")), run, "result", "patch")
            ready += 1
            if ready == 12:
                release.set()
            await release.wait()
            return await journal.claim(
                {"state": "outcome_unknown", "head_revision": "b" * 40, "method": "squash", "reason_codes": []}, {"contender": index}
            )

    try:
        async with asyncio.timeout(15):
            claimed = await asyncio.gather(*(contender(index) for index in range(12)))
        assert claimed.count(True) == 1
        async with sessions() as db:
            journal = Journal(SimpleNamespace(db=db, actor=SimpleNamespace(user_id="owner")), run, "result", "patch")
            result = await journal.record({"state": "waiting", "head_revision": "b" * 40, "reason_codes": []})
            assert result["merge"]["state"] == "outcome_unknown" and result["merge"]["method"] == "squash"
            assert "merge_workflow" not in result
    finally:
        await engine.dispose()
