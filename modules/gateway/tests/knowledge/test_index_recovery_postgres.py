"""Actual PostgreSQL fencing, audit replay, and competing ingestion admission."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4, uuid5

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.auth.dependencies import get_current_user
from src.knowledge import index_recovery_routes as recovery
from src.knowledge import routes
from src.knowledge.ingestion_authority import authorize_ingestion
from src.knowledge.ingestion_callback_grant import mint_ingestion_grant, verify_ingestion_grant
from src.knowledge.ingestion_catalog import catalog_command
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401


@pytest.fixture
async def store(pg_url, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENT_RUN_CREDENTIAL_KEY", "synthetic-recovery-test-key")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[3] / "agent-context/alembic",
        env={**os.environ, "AC_DATABASE_URL": to_async_url(pg_url), "AC_RDS_IAM_AUTH": "false"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    engine = create_async_engine(to_async_url(pg_url))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    actor = SimpleNamespace(user_id="owner", org_id="tenant-a", is_admin=False)
    access = SimpleNamespace(member_id="canonical-owner", product=SimpleNamespace(owner_user_id="canonical-owner", archived_at=None))
    # Product membership is external to this database. Keep actual per-row tenant
    # and contributor/owner authorization and all ingestion SQL/locks in the test.
    monkeypatch.setattr(routes, "require_product_access", AsyncMock(return_value=access))
    app = FastAPI()
    app.include_router(recovery.router)

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_agent_context_db] = session
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        yield factory, client, actor, access
    await engine.dispose()


async def seed(factory, *, status="queued", tenant="tenant-a", metadata=None):
    asset = str(uuid4())
    token = mint_ingestion_grant(asset_id=asset, tenant_id=tenant)
    attempt = verify_ingestion_grant(token).attempt_id
    async with factory() as db:
        await db.execute(
            text("""INSERT INTO knowledge_assets
        (id,asset_type,source_ref,tenant_id,product_id,status,registered_by,ingestion_attempt_id,callback_grant_sha256,metadata)
        VALUES(CAST(:id AS uuid),'repo',:source,:tenant,:product,:status,'owner',CAST(:attempt AS uuid),:digest,CAST(:metadata AS jsonb))"""),
            {
                "id": asset,
                "source": "https://github.com/fixture/" + asset,
                "tenant": tenant,
                "product": str(uuid4()),
                "status": status,
                "attempt": attempt,
                "digest": hashlib.sha256(token.encode()).hexdigest(),
                "metadata": json.dumps(metadata or {"retained": "prior evidence"}),
            },
        )
        await db.commit()
    return (
        asset,
        token,
        {"request_id": str(uuid4()), "expected_attempt_id": attempt, "reason": "Cancel the queued attempt that has not created an index run."},
    )


async def cancel(client, asset, body):
    return await client.post(f"/agent-context/assets/{asset}/cancel-unstarted", json=body)


async def row(factory, asset):
    async with factory() as db:
        return (await db.execute(text("SELECT * FROM knowledge_assets WHERE id=CAST(:id AS uuid)"), {"id": asset})).mappings().one()


async def test_fence_retains_evidence_blocks_old_grant_and_replays_without_new_work(store):
    factory, client, _, _ = store
    asset, token, body = await seed(factory)
    before = await client.get(f"/agent-context/assets/{asset}/indexing-recovery")
    assert before.status_code == 200 and before.json()["can_cancel_unstarted"]
    assert before.json()["attempt_id"] == body["expected_attempt_id"]
    first = await cancel(client, asset, body)
    assert first.status_code == 200, first.text
    receipt = first.json()
    assert receipt["status"] == "cancelled_before_index_run"
    assert receipt["automatic_retry"] is receipt["accounting_adjusted"] is False
    assert receipt["worker_cleanup"] == "not_observed"
    after = await row(factory, asset)
    assert after["status"] == "failed" and after["ingestion_attempt_id"] is after["callback_grant_sha256"] is None
    assert after["metadata"]["retained"] == "prior evidence"
    assert after["metadata"][recovery.HISTORY] == [{"receipt": receipt, "signature": recovery.seal(receipt)}]
    async with factory() as db:
        with pytest.raises(HTTPException) as denied:
            await authorize_ingestion(token, db)
        assert denied.value.status_code == 403
    # Replay remains read-only even after another native request replaced it.
    new_attempt = uuid4()
    async with factory() as db:
        await db.execute(
            text("UPDATE knowledge_assets SET status='queued',ingestion_attempt_id=:attempt WHERE id=CAST(:id AS uuid)"),
            {"attempt": new_attempt, "id": asset},
        )
        await db.commit()
    assert (await cancel(client, asset, body)).json() == receipt
    assert (await row(factory, asset))["ingestion_attempt_id"] == new_attempt
    assert (await cancel(client, asset, {**body, "reason": "Different cancellation reason"})).status_code == 409


@pytest.mark.parametrize("status", ["running", "complete", "partial", "incomplete"])
async def test_any_current_index_run_refuses_cancellation_even_if_asset_still_queued(store, status):
    factory, client, _, _ = store
    asset, _, body = await seed(factory)
    async with factory() as db:
        await db.execute(
            text("INSERT INTO index_runs(id,status,started_at) VALUES(:run,:status,NOW())"),
            {"run": uuid5(UUID(body["expected_attempt_id"]), asset), "status": status},
        )
        await db.commit()
    result = await cancel(client, asset, body)
    assert result.status_code == 409
    assert (await row(factory, asset))["status"] == "queued"


@pytest.mark.parametrize("status", ["indexing", "complete", "partial", "failed"])
async def test_started_or_terminal_asset_is_not_recovered(store, status):
    factory, client, _, _ = store
    asset, _, body = await seed(factory, status=status)
    assert (await cancel(client, asset, body)).status_code == 409


async def test_authority_and_expected_attempt_are_required(store):
    factory, client, actor, access = store
    asset, _, body = await seed(factory)
    assert (await cancel(client, asset, {**body, "expected_attempt_id": str(uuid4())})).status_code == 409
    actor.org_id = "other-tenant"
    assert (await cancel(client, asset, body)).status_code == 404
    actor.org_id = "tenant-a"
    actor.user_id = access.member_id = "other-member"
    assert (await cancel(client, asset, body)).status_code == 403


async def test_stale_old_plan_and_old_run_never_substitute_for_current_attempt(store):
    factory, client, _, _ = store
    old_run = uuid4()
    asset, _, body = await seed(factory, metadata={"context_plan": {"run_id": str(old_run), "attempt_id": str(uuid4())}})
    async with factory() as db:
        await db.execute(text("INSERT INTO index_runs(id,status,started_at) VALUES(:run,'complete',NOW())"), {"run": old_run})
        await db.commit()
    assert (await cancel(client, asset, body)).status_code == 200
    assert (await row(factory, asset))["metadata"]["context_plan"]["run_id"] == str(old_run)


async def test_customer_metadata_cannot_forge_a_cancellation_receipt(store):
    factory, client, _, _ = store
    asset, _, body = await seed(factory, metadata={recovery.HISTORY: [{"receipt": {"status": "cancelled_before_index_run"}, "signature": "forged"}]})
    assert (await cancel(client, asset, body)).status_code == 409
    assert (await row(factory, asset))["status"] == "queued"


async def test_current_native_operation_cannot_be_cancelled_around_its_recovery_gates(store):
    factory, client, _, _ = store
    asset, _, body = await seed(factory)
    async with factory() as db:
        await db.execute(
            text("UPDATE knowledge_assets SET metadata=CAST(:metadata AS jsonb) WHERE id=CAST(:id AS uuid)"),
            {"id": asset, "metadata": json.dumps({"context_plan": {"attempt_id": body["expected_attempt_id"], "operation_id": str(uuid4())}})},
        )
        await db.commit()
    view = await client.get(f"/agent-context/assets/{asset}/indexing-recovery")
    assert view.json()["native_operation"] and not view.json()["can_cancel_unstarted"]
    assert (await cancel(client, asset, body)).status_code == 409
    assert (await row(factory, asset))["status"] == "queued"


async def test_worker_holding_authority_lock_can_start_before_cancel_but_is_never_replayed(store):
    factory, client, _, _ = store
    asset, token, body = await seed(factory)
    async with factory() as worker:
        authority = await authorize_ingestion(token, worker)
        competing = asyncio.create_task(cancel(client, asset, body))
        try:
            await asyncio.sleep(0.05)
            assert not competing.done()
            await catalog_command(worker, authority, "create_index_run", {})
            await worker.commit()
            assert (await competing).status_code == 409
        finally:
            if not competing.done():
                competing.cancel()
    assert (await row(factory, asset))["status"] == "queued"
