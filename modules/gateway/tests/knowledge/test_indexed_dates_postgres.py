"""Successful indexing dates remain stable through failed or running refreshes."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.knowledge.routes import _set_indexed_dates
from src.knowledge.schemas import AssetResponse
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("asset_type", ["doc", "url", "repo"])
async def test_indexed_date_is_latest_success_for_exact_asset(pg_url, asset_type):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    asset_id, empty_id, unrelated_id = (str(uuid4()) for _ in range(3))
    async with engine.begin() as db:
        await db.execute(text("CREATE TABLE index_runs(id uuid PRIMARY KEY, status text, completed_at timestamptz)"))
        await db.execute(text("CREATE TABLE index_run_stages(run_id uuid, repo text)"))
        for owner, state, timestamp in [
            (asset_id, "complete", "2026-11-09T00:00:00Z"),
            (asset_id, "complete", "2026-11-10T00:00:00Z"),
            (asset_id, "partial", "2026-11-16T00:00:00Z"),
            (asset_id, "running", None),
            (empty_id, "partial", "2026-11-16T00:00:00Z"),
            (unrelated_id, "complete", "2026-11-17T00:00:00Z"),
        ]:
            run_id = str(uuid4())
            await db.execute(
                text("INSERT INTO index_runs VALUES(CAST(:id AS uuid),:status,CAST(:at AS timestamptz))"),
                {"id": run_id, "status": state, "at": datetime.fromisoformat(timestamp) if timestamp else None},
            )
            await db.execute(text("INSERT INTO index_run_stages VALUES(CAST(:id AS uuid),:asset)"), {"id": run_id, "asset": owner})
    assets = [
        AssetResponse(
            id=identifier,
            asset_type=asset_type,
            source_ref="https://example.com/source",
            product_id="coach",
            status="indexing",
            created_at=datetime(2026, 11, 1, tzinfo=UTC),
            updated_at=datetime(2026, 11, 18, tzinfo=UTC),
        )
        for identifier in [asset_id, empty_id]
    ]
    async with AsyncSession(engine) as db:
        await _set_indexed_dates(db, assets)
    assert assets[0].last_indexed_at == datetime(2026, 11, 10, tzinfo=UTC)
    assert assets[1].last_indexed_at is None
    await engine.dispose()
