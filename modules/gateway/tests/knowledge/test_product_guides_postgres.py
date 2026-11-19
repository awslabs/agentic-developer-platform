"""Guide queries execute through asyncpg, including filters and bounded reads."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.auth.dependencies import get_current_user
from src.knowledge import guide_routes
from src.knowledge.ingestion_authority import IngestionAuthority
from src.knowledge.ingestion_catalog import catalog_command
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from tests.knowledge.test_product_postgres import migrate
from tests.migrations import conftest_postgres as postgres

pg_server = postgres.pg_server
pg_url = postgres.pg_url


@pytest.fixture
async def guide_database(pg_url, monkeypatch):
    engine = create_async_engine(postgres.to_async_url(pg_url))
    async with engine.begin() as connection:
        await connection.execute(
            text("""CREATE TABLE knowledge_assets (
            id uuid PRIMARY KEY, tenant_id text NOT NULL, product_id text NOT NULL,
            ingestion_attempt_id uuid NOT NULL, product_source jsonb,
            status text NOT NULL, metadata jsonb NOT NULL,
            display_name text, source_ref text NOT NULL)""")
        )
        await connection.execute(text("CREATE TABLE l5_contribution_records (record_key varchar(256) PRIMARY KEY)"))
        await connection.run_sync(lambda sync: migrate(sync, "019_product_understanding.py"))
    monkeypatch.setattr(guide_routes, "require_product_access", AsyncMock())
    try:
        async with async_sessionmaker(engine)() as database:
            yield database
    finally:
        await engine.dispose()


async def add_guide(database, number, count=1, *, binding=None, role="developer", objective="understand", tenant="tenant-a", product="product-a"):
    guide_id = str(uuid.UUID(int=number))
    asset_id = str(uuid.UUID(int=number + 100))
    attempt_id = str(uuid.UUID(int=number + 200))
    await database.execute(
        text("""INSERT INTO knowledge_assets VALUES (
            CAST(:asset AS uuid), :tenant, :product, CAST(:attempt AS uuid),
            CAST(:binding AS jsonb), 'complete', '{"context_plan":{"source_revision":"revision-a"}}',
            'Example repository', 'https://github.com/fixture/service')"""),
        {"asset": asset_id, "tenant": tenant, "product": product, "attempt": attempt_id, "binding": json.dumps(binding) if binding else None},
    )
    await database.execute(
        text("""INSERT INTO understanding_publications (
            id, asset_id, tenant_id, product_id, attempt_id, binding_generation, source_revision,
            source_hash, producer, producer_version, configuration_revision, state, artifact_manifest)
            VALUES (CAST(:guide AS uuid), CAST(:asset AS uuid), :tenant, :product, CAST(:attempt AS uuid),
            1, 'revision-a', :hash, 'documentation', 'markdown-v1', 1, 'current', '[]')"""),
        {"guide": guide_id, "asset": asset_id, "tenant": tenant, "product": product, "attempt": attempt_id, "hash": "a" * 64},
    )
    await database.execute(
        text("""INSERT INTO understanding_records (
            publication_id, record_id, kind, record_revision, native_ref, payload, evidence_refs, origin, coverage)
            VALUES (CAST(:guide AS uuid), :record, 'item', 1, '{}', CAST(:payload AS jsonb), '[]', 'inferred', '{"status":"complete"}')"""),
        [
            {
                "guide": guide_id,
                "record": f"section-{number:04}-{index:04}",
                "payload": json.dumps(
                    {
                        "title": "Usage",
                        "body": "Frozen source",
                        "order": index,
                        "role": role,
                        "objective": objective,
                    }
                ),
            }
            for index in range(count)
        ],
    )
    return guide_id, asset_id


async def test_postgres_http_list_and_detail_with_optional_uuid(guide_database):
    guide_id, asset_id = await add_guide(guide_database, 1)
    await add_guide(guide_database, 2, tenant="tenant-b")
    await add_guide(guide_database, 3, product="product-b")
    app = FastAPI()
    app.include_router(guide_routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(org_id="tenant-a")
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_agent_context_db] = lambda: guide_database
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        base = "/agent-context/products/product-a/guides"
        listing = await client.get(base)
        detail = await client.get(f"{base}/{guide_id}")
        assert listing.status_code == detail.status_code == 200
        assert listing.json()["guides"] == [detail.json()]
        assert detail.json()["source_id"] == asset_id
        assert detail.json()["source_name"] == "Example repository"
        assert detail.json()["indexed_at"]


@pytest.mark.parametrize("filter_name", ["source", "role", "objective"])
async def test_filters_precede_section_limit(guide_database, filter_name):
    await add_guide(guide_database, 1, count=1000)
    guide_id, asset_id = await add_guide(guide_database, 2, role="operator", objective="deploy")
    filters = {filter_name: {"source": asset_id, "role": "operator", "objective": "deploy"}[filter_name]}
    actor = SimpleNamespace(org_id="tenant-a")
    listing = await guide_routes.read_guides(guide_database, object(), actor, "product-a", **filters)
    detail = await guide_routes.read_guides(guide_database, object(), actor, "product-a", guide_id=guide_id, **filters)
    assert listing == detail
    assert len(listing) == 1 and listing[0]["guide_id"] == guide_id
    assert len(listing[0]["sections"]) == 1
    assert listing[0]["coverage"] == {"status": "complete"}


async def test_rejected_bindings_do_not_exhaust_result_budget(guide_database, monkeypatch):
    await add_guide(guide_database, 1, count=1000, binding={"binding_id": "revoked-one"})
    await add_guide(guide_database, 2, count=1000, binding={"binding_id": "revoked-two"})
    guide_id, _ = await add_guide(guide_database, 3)
    grant = AsyncMock(side_effect=HTTPException(404))
    monkeypatch.setattr(guide_routes, "current_grant", grant)
    listing = await guide_routes.read_guides(guide_database, object(), SimpleNamespace(org_id="tenant-a"), "product-a")
    assert [guide["guide_id"] for guide in listing] == [guide_id]
    assert listing[0]["coverage"] == {"status": "complete"}
    assert grant.await_count == 2


async def test_usable_section_limit_reports_truncation(guide_database):
    await add_guide(guide_database, 1, count=1000)
    await add_guide(guide_database, 2)
    listing = await guide_routes.read_guides(guide_database, object(), SimpleNamespace(org_id="tenant-a"), "product-a")
    assert sum(len(guide["sections"]) for guide in listing) == 1000
    assert all(guide["coverage"] == {"status": "partial", "truncated": True} for guide in listing)


@pytest.mark.parametrize("recorded", [None, {}, {"structure": "00000000-0000-0000-0000-000000000009"}])
async def test_same_attempt_dependency_evidence_survives_missing_receipt(guide_database, monkeypatch, recorded):
    from src.knowledge import product_storage, understanding_admission

    guide_id, asset_id = await add_guide(guide_database, 1)
    attempt_id = str(uuid.UUID(int=201))
    authority = IngestionAuthority(
        asset_id=asset_id,
        attempt_id=attempt_id,
        asset_type="repo",
        source_ref="https://github.com/fixture/service",
        tenant_id="tenant-a",
        product_id="product-a",
        project_id=None,
        owner_sub=None,
        installation_id=None,
    )
    plan = {
        "source_revision": "revision-a",
        "configuration_revision": 1,
        "binding_generation": 1,
        "configuration": {"capabilities": {"structure": False, "impact": False}, "engines": {"documentation": "markdown-v1"}},
    }
    await guide_database.execute(
        text("UPDATE knowledge_assets SET metadata=CAST(:metadata AS jsonb)"), {"metadata": json.dumps({"context_plan": plan})}
    )
    if recorded is not None:
        await guide_database.execute(
            text("UPDATE understanding_records SET payload=payload || CAST(:dependencies AS jsonb)"),
            {"dependencies": json.dumps({"dependencies": recorded})},
        )
    await guide_database.execute(text("CREATE TABLE index_runs (id uuid PRIMARY KEY, status text)"))
    await guide_database.execute(text("INSERT INTO index_runs VALUES (CAST(:run AS uuid), 'running')"), {"run": authority.run_id})
    await guide_database.execute(
        text("""CREATE TABLE index_run_stages (
        id uuid PRIMARY KEY, run_id uuid, repo text, stage text, status text, attempts int,
        started_at timestamptz, completed_at timestamptz, verified_at timestamptz, artifact_ref text, metrics jsonb, error text)""")
    )
    monkeypatch.setattr(product_storage, "load_storage", AsyncMock(return_value=object()))
    monkeypatch.setattr(understanding_admission, "verified_objects", lambda *args: {})
    result = await catalog_command(
        guide_database,
        authority,
        "checkpoint_stage",
        {
            "stage": "deepwiki",
            "producer": "documentation",
            "producer_version": "markdown-v1",
            "source_revision": "revision-a",
            "source_hash": "a" * 64,
            "configuration_revision": 1,
            "binding_generation": 1,
            "dependencies": {},
        },
    )
    metrics = await guide_database.scalar(text("SELECT metrics FROM index_run_stages"))
    if recorded == {}:
        assert result["publication_id"] == guide_id
        assert metrics["publication_id"] == guide_id
    else:
        assert result is None and metrics is None
