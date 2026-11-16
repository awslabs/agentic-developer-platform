"""Concurrent request claims exercise PostgreSQL row locks, not SQLite emulation."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from l5_services import security_remediation
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from sqlalchemy import ForeignKeyConstraint, MetaData, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_security_remediation_merge as flow
from src.l5_security_remediation import source_repository
from src.l5_security_remediation_merge import Journal
from src.products.models import ProductSourceBinding
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from tests.products.test_l5_security_remediation_merge import FROZEN, HEAD, PLAN, RECEIPT


@pytest.mark.integration
async def test_twelve_concurrent_requests_claim_only_one_merge_and_cannot_erase_it(pg_url):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    # Exercise the actual receipt table's PK, JSONB and locks in an isolated DB.
    # Its unrelated result-parent FK is omitted so this test requires no provider run.
    table = SecurityRemediation.__table__.to_metadata(MetaData())
    for constraint in list(table.constraints):
        if isinstance(constraint, ForeignKeyConstraint):
            table.constraints.remove(constraint)
    attempts = SecurityRemediationAttempt.__table__.to_metadata(table.metadata)
    async with engine.begin() as conn:
        await conn.run_sync(table.create)
        await conn.run_sync(attempts.create)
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
            journal.expected_plan = deepcopy(PLAN)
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
            journal.expected_plan = deepcopy(PLAN)
            result = await journal.record({"state": "waiting", "head_revision": "b" * 40, "reason_codes": []})
            assert result["merge"]["state"] == "outcome_unknown" and result["merge"]["method"] == "squash"
            assert "merge_workflow" not in result
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.parametrize("pause_at", ["prepare", "claim", "record"])
async def test_merge_and_verify_lock_receipt_before_source_across_commits(pg_url, monkeypatch, pause_at):  # noqa: F811
    """A competing real verify must wait for the receipt, never hold it while
    waiting for merge's source lock. Cover initial inspection, post-prepare
    authority, and post-claim read reconciliation with actual PostgreSQL locks.
    """
    engine = create_async_engine(to_async_url(pg_url))
    async with engine.begin() as connection:
        for model in (SecurityRemediation, SecurityRemediationAttempt, ProductSourceBinding):
            table = model.__table__.to_metadata(MetaData())
            for constraint in list(table.constraints):
                if isinstance(constraint, ForeignKeyConstraint):
                    table.constraints.remove(constraint)
            await connection.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    actor = SimpleNamespace(user_id="owner", org_id="tenant", account_type="human")
    source = {
        "tenant_id": "tenant",
        "project_id": "project",
        "record_type": "repository_commit",
        "source_connection_id": "connection",
        "record_id": "123",
        "record_revision": "a" * 40,
    }
    run = SimpleNamespace(tenant_id="tenant", product_id="product", project_id="project", configuration_id="config", input={"sources": [source]})
    receipt = {**deepcopy(RECEIPT), "task_id": "tsk_00000000-0000-4000-8000-000000000001"}
    async with sessions() as db:
        db.add(
            SecurityRemediation(
                tenant_id="tenant", result_id="result", artifact_id="patch", actor_id="owner", receipt=receipt, updated_at=datetime.now(UTC)
            )
        )
        db.add(
            ProductSourceBinding(
                tenant_id="tenant",
                id="source",
                project_id="project",
                kind="repository",
                provider="github",
                installation_id="connection",
                namespace="example",
                native_id="123",
                desired={},
                status="healthy",
            )
        )
        await db.commit()

    # Keep the production source query and its FOR UPDATE lock. External
    # ownership/provider observations are deterministic, with no network calls.
    monkeypatch.setattr("src.products.routes.scoped_product", AsyncMock())
    monkeypatch.setattr("src.products.source_routes.connection_access", AsyncMock(return_value=SimpleNamespace(installation_id="123")))
    monkeypatch.setattr("src.products.l5_branch_sources.repository_owned_by_mapping", lambda *_: True)
    github = SimpleNamespace(get_installation_repository=AsyncMock(return_value={"full_name": "example/app"}))
    monkeypatch.setattr(flow, "selection", AsyncMock(return_value=(None, run, None)))
    monkeypatch.setattr(security_remediation, "selection", AsyncMock(return_value=(None, run, None)))
    source_held, release_merge, verify_source_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    stage = "prepare"
    tasks = []
    merge_db, verify_db = sessions(), sessions()
    try:
        merge_pid = await merge_db.scalar(text("SELECT pg_backend_pid()"))
        verify_pid = await verify_db.scalar(text("SELECT pg_backend_pid()"))

        async def observed(db, phase):
            if db is verify_db:
                verify_source_entered.set()
            await source_repository(db, actor, run, github_client=github)
            if db is merge_db and phase == pause_at and not source_held.is_set():
                source_held.set()
                await release_merge.wait()
            return {"state": "completed", "publication": receipt["publication"], "validated_commit": HEAD}

        def store(db):
            async def task(*_):
                return await observed(db, "prepare")

            return SimpleNamespace(session=db, actor_id="owner", security_remediation_task=task, clock=lambda: datetime.now(UTC))

        async def task_observation(*_, db, **__):
            return await observed(db, "task"), FROZEN

        async def authority(backend, *_args, **_kwargs):
            await observed(backend.db, stage)

        async def advance(**kwargs):
            nonlocal stage
            stage = "claim"
            await kwargs["authorize"]()
            assert await kwargs["claim"]({"state": "outcome_unknown", "head_revision": HEAD, "reason_codes": []}, {})
            stage = "record"
            await kwargs["authorize_read"]()
            return await kwargs["record"](
                {"state": "merged", "head_revision": HEAD, "merge_commit": "c" * 40, "reason_codes": []}, after_attempt=True
            )

        monkeypatch.setattr(flow, "task_observation", task_observation)
        monkeypatch.setattr(flow, "authorize", authority)
        monkeypatch.setattr(flow, "advance", advance)
        backend = SimpleNamespace(db=merge_db, actor=actor, result_store=AsyncMock(return_value=store(merge_db)))

        async def verify():
            result = await security_remediation.inspect(store(verify_db), "result", "patch", refresh=True)
            # Also close the read-only attempted-merge early-return transaction.
            await verify_db.commit()
            return result

        tasks.append(asyncio.create_task(flow.start(backend, "product", "project", "result", "patch")))
        async with asyncio.timeout(10):
            await source_held.wait()
            tasks.append(asyncio.create_task(verify()))
            async with engine.connect() as observer:
                while True:
                    blockers = await observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": verify_pid})
                    if merge_pid in blockers:
                        break
                    assert not tasks[1].done(), "verify bypassed merge's receipt lock"
                    await asyncio.sleep(0.01)
            assert not verify_source_entered.is_set(), "verify acquired receipt after merge acquired source"
            release_merge.set()
            merged, verified = await asyncio.gather(*tasks)
        assert merged["merge"]["state"] == "merged"
        assert merged["fixed"] is False and verified["task_id"] == receipt["task_id"]
        saved = await merge_db.get(SecurityRemediation, ("tenant", "result", "patch"), populate_existing=True)
        assert saved.receipt["merge"]["state"] == "merged" and saved.receipt["merge_workflow"]["attempted"] is True
    finally:
        release_merge.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await merge_db.close()
        await verify_db.close()
        await engine.dispose()
