"""Source-qualified guide read and isolation assertions for SCN-01."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from src.auth.dependencies import get_current_user
from src.knowledge import guide_routes
from src.knowledge.ingestion_authority import IngestionAuthority
from src.knowledge.ingestion_catalog import catalog_command
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db


def example(tenant="tenant-a", product="product-a", guide="00000000-0000-0000-0000-000000000001"):
    return {
        "guide_id": guide,
        "indexed_at": datetime(2026, 11, 19, 6, 0, tzinfo=UTC),
        "display_name": "Learning service",
        "source_ref": "https://example.test/repo",
        "asset_id": "asset-a",
        "source_revision": "rev-a",
        "producer_version": "markdown-v1",
        "configuration_revision": 2,
        "binding_generation": 1,
        "record_id": "asset-a:1",
        "product_source": None,
        "payload": {"title": "Usage", "body": "See source", "order": 1, "role": "developer", "objective": "understand"},
        "evidence_refs": [{"bucket": "bucket", "version_id": "v1", "start": 0, "end": 12}],
        "coverage": {"status": "complete"},
        "tenant": tenant,
        "product": product,
    }


@pytest.mark.asyncio
async def test_scoped_sections_and_clients(monkeypatch):
    actor = SimpleNamespace(org_id="tenant-a")
    monkeypatch.setattr(guide_routes, "require_product_access", AsyncMock())
    rows = [example(), example("tenant-b", "product-b", "00000000-0000-0000-0000-000000000002")]

    class Context:
        async def execute(self, statement, params):
            assert "p.tenant_id=:tenant AND p.product_id=:product" in str(statement)
            selected = [
                row
                for row in rows
                if row["tenant"] == params["tenant"]
                and row["product"] == params["product"]
                and (not params["guide"] or row["guide_id"] == params["guide"])
            ]
            return SimpleNamespace(mappings=lambda: selected)

    context = Context()
    listing = await guide_routes.read_guides(context, object(), actor, "product-a", source="asset-a", role="developer", objective="understand")
    detail = await guide_routes.read_guides(context, object(), actor, "product-a", guide_id=listing[0]["guide_id"])
    assert listing == detail and len(listing) == 1
    assert listing[0]["sections"][0]["citations"][0]["version_id"] == "v1"
    assert await guide_routes.read_guides(context, object(), actor, "product-a", source="asset-b") == []


@pytest.mark.asyncio
async def test_inaccessible_product_does_not_disclose_guide(monkeypatch):
    monkeypatch.setattr(guide_routes, "require_product_access", AsyncMock(side_effect=HTTPException(404)))
    with pytest.raises(HTTPException) as error:
        await guide_routes.read_guides(None, object(), SimpleNamespace(org_id="tenant-b"), "product-a")
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_http_list_and_detail_share_current_publication(monkeypatch):
    monkeypatch.setattr(guide_routes, "require_product_access", AsyncMock())
    row = example()

    class Context:
        async def execute(self, statement, params):
            assert params["tenant"] == "tenant-a" and params["product"] == "product-a"
            if "FROM knowledge_assets" in str(statement):
                return SimpleNamespace(mappings=lambda: [])
            return SimpleNamespace(mappings=lambda: [row] if params["guide"] in (None, row["guide_id"]) else [])

    app = FastAPI()
    app.include_router(guide_routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(org_id="tenant-a")
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_agent_context_db] = Context
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        base = "/agent-context/products/product-a/guides"
        listing = await client.get(base, params={"role": "developer", "source": "asset-a"})
        detail = await client.get(f"{base}/{row['guide_id']}")
        assert listing.status_code == detail.status_code == 200
        assert listing.json()["guides"] == [detail.json()]
        assert detail.json()["source_name"] == "Learning service"
        assert detail.json()["indexed_at"] == "2026-11-19T06:00:00+00:00"
        assert detail.headers["cache-control"] == "no-store"
        assert (await client.get(base, params={"role": "other"})).json() == {"guides": []}
        assert (await client.get(f"{base}/{row['guide_id']}", params={"role": "other"})).status_code == 404
        assert (await client.get(f"{base}/{row['guide_id']}", params={"source": "asset-b"})).status_code == 404
        assert (await client.get(f"{base}/{row['guide_id']}", params={"objective": "other"})).status_code == 404
        assert (await client.get(f"{base}/invalid")).status_code == 404


@pytest.mark.asyncio
async def test_partial_engine_failure_and_untrusted_content(monkeypatch):
    monkeypatch.setattr(guide_routes, "require_product_access", AsyncMock())
    actor = SimpleNamespace(org_id="tenant-a")
    available = example()
    available["payload"]["body"] = '<script>alert("unsafe")</script>'
    asset_a, asset_b = str(uuid.uuid4()), str(uuid.uuid4())
    attempt = str(uuid.uuid4())
    available["asset_id"] = asset_a
    failed_stage = str(uuid.uuid5(uuid.uuid5(uuid.UUID(attempt), asset_b), "deepwiki"))
    failed_map = str(uuid.uuid5(uuid.uuid5(uuid.UUID(attempt), asset_a), "graphrag"))
    assets = [
        {"asset_id": asset_a, "attempt_id": attempt, "product_source": None, "generation": "1"},
        {"asset_id": asset_b, "attempt_id": attempt, "product_source": None, "generation": "1"},
    ]

    class Context:
        async def execute(self, statement, params):
            query = str(statement)
            assert params.get("tenant", "tenant-a") == "tenant-a"
            if "FROM knowledge_assets" in query:
                assert "product_id=:product" in query and "status IN ('complete','partial')" in query
                return SimpleNamespace(mappings=lambda: assets)
            if "FROM index_run_stages" in query:
                assert "status='failed'" in query
                return SimpleNamespace(
                    mappings=lambda: [{"stage_id": stage} for stage in (failed_stage, failed_map) if uuid.UUID(stage) in params["stage_ids"]]
                )
            assert "p.state='current'" in query
            return SimpleNamespace(mappings=lambda: [available] if params["guide"] in (None, available["guide_id"]) else [])

    context = Context()
    app = FastAPI()
    app.include_router(guide_routes.router)
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_agent_context_db] = lambda: context
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        base = "/agent-context/products/product-a/guides"
        listing = (await client.get(base)).json()
        assert listing["coverage"] == {"status": "partial", "unavailable_stages": ["documentation", "optional_map"]}
        assert listing["guides"][0]["sections"][0]["body"] == available["payload"]["body"]
        assert listing["guides"][0]["coverage"]["status"] == "partial"
        detail = (await client.get(f"{base}/{available['guide_id']}")).json()
        assert detail["coverage"]["unavailable_stages"] == ["optional_map"]
        missing = (await client.get(base, params={"source": asset_b})).json()
        assert missing == {"guides": [], "coverage": {"status": "partial", "unavailable_stages": ["documentation"]}}
        assert (await client.get(base, params={"source": "other-source"})).json() == {"guides": []}


@pytest.mark.asyncio
async def test_failed_stages_do_not_disclose_revoked_source(monkeypatch):
    monkeypatch.setattr(guide_routes, "require_product_access", AsyncMock())
    monkeypatch.setattr(guide_routes, "current_grant", AsyncMock(side_effect=HTTPException(404)))
    asset_id, attempt_id = str(uuid.uuid4()), str(uuid.uuid4())

    class Context:
        async def execute(self, statement, params):
            if "FROM knowledge_assets" in str(statement):
                return SimpleNamespace(
                    mappings=lambda: [
                        {
                            "asset_id": asset_id,
                            "attempt_id": attempt_id,
                            "product_source": {"binding_id": "revoked"},
                            "generation": "1",
                        }
                    ]
                )
            raise AssertionError("Revoked source must not expose stage records")

    assert await guide_routes.unavailable_guide_stages(Context(), object(), SimpleNamespace(org_id="tenant-a"), "product-a", "revoked") == []


@pytest.mark.asyncio
async def test_superseded_or_stale_sections_cannot_appear_current(monkeypatch):
    monkeypatch.setattr(guide_routes, "require_product_access", AsyncMock())
    previous = example(guide="00000000-0000-0000-0000-000000000001")
    latest = example(guide="00000000-0000-0000-0000-000000000002")
    latest["source_revision"] = "rev-b"
    latest["payload"] = {**latest["payload"], "body": "new behavior", "source_revision": "rev-b"}
    previous["state"] = "superseded"
    latest["state"] = "current"

    class Context:
        async def execute(self, statement, params):
            query = str(statement)
            assert "p.state='current'" in query
            assert "asset.ingestion_attempt_id=p.attempt_id" in query
            assert "asset.metadata->'context_plan'->>'source_revision'=p.source_revision" in query
            current_revision = "rev-b"
            selected = [
                row
                for row in (previous, latest)
                if row["state"] == "current" and row["source_revision"] == current_revision and params["guide"] in (None, row["guide_id"])
            ]
            return SimpleNamespace(mappings=lambda: selected)

    actor = SimpleNamespace(org_id="tenant-a")
    assert [guide["guide_id"] for guide in await guide_routes.read_guides(Context(), object(), actor, "product-a")] == [latest["guide_id"]]
    assert await guide_routes.read_guides(Context(), object(), actor, "product-a", guide_id=previous["guide_id"]) == []
    latest["source_revision"] = "rev-a"
    assert await guide_routes.read_guides(Context(), object(), actor, "product-a", guide_id=latest["guide_id"]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("dependencies", [{}, {"structure": "00000000-0000-0000-0000-000000000009"}])
@pytest.mark.parametrize("implementation", [None, "e" * 64])
async def test_same_attempt_admission_recovers_before_stage_receipt(monkeypatch, dependencies, implementation):
    from src.knowledge import product_storage, understanding_admission

    asset_id, attempt_id, publication_id = (str(uuid.uuid4()) for _ in range(3))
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
    artifact = {
        "bucket": "fixture",
        "object_key": "tenants/tenant-a/products/product-a/content/assets/" + asset_id + "/attempts/" + attempt_id + "/guides/file",
        "version_id": "v1",
        "sha256": "a" * 64,
    }
    plan = {
        "source_revision": "b" * 40,
        "configuration_revision": 2,
        "binding_generation": 1,
        "configuration": {
            "capabilities": {"structure": bool(dependencies), "impact": False},
            "engines": {"documentation": "markdown-v1", "structure": "scip-v1"},
        },
    }
    identity = {
        "stage": "deepwiki",
        "producer": "documentation",
        "producer_version": "markdown-v1",
        "source_revision": plan["source_revision"],
        "source_hash": "c" * 64,
        "configuration_revision": 2,
        "binding_generation": 1,
        "dependencies": dependencies,
        **({"implementation_sha256": implementation} if implementation else {}),
    }
    row = {"id": publication_id, "attempt_id": attempt_id, "artifact_manifest": [artifact]}
    statements = []

    class Database:
        recorded_dependencies = dependencies
        previous_metrics = None
        recorded_implementation = implementation

        async def scalar(self, statement, params):
            if "context_plan" in str(statement):
                return plan
            if "producer='structure'" in str(statement):
                return dependencies["structure"]
            if "SELECT metrics" in str(statement):
                return self.previous_metrics
            if "BOOL_AND" in str(statement):
                import json

                return self.recorded_dependencies == json.loads(params["dependencies"]) and self.recorded_implementation == params["implementation"]
            return None

        async def execute(self, statement, params):
            statements.append((str(statement), params))
            selected = row if "SELECT id, attempt_id, artifact_manifest" in str(statement) and params["hash"] == identity["source_hash"] else None
            return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: selected))

    verified = []
    monkeypatch.setattr(product_storage, "load_storage", AsyncMock(return_value=SimpleNamespace(bucket="fixture")))
    monkeypatch.setattr(understanding_admission, "verified_objects", lambda owner, storage, artifacts: verified.extend(artifacts))
    db = Database()
    resumed = await catalog_command(db, authority, "checkpoint_stage", identity)
    assert resumed == {"publication_id": publication_id, "artifacts": [artifact]}
    assert len(verified) == 1 and verified[0].version_id == "v1"
    assert any("INSERT INTO index_run_stages" in statement for statement, _ in statements)
    db.recorded_implementation = "f" * 64
    assert await catalog_command(db, authority, "checkpoint_stage", identity) is None
    db.recorded_implementation = implementation
    db.previous_metrics = {"publication_id": publication_id, **({"structure_publication_id": dependencies["structure"]} if dependencies else {})}
    fingerprinted = {**identity, "implementation_sha256": "e" * 64}
    assert await catalog_command(db, authority, "checkpoint_stage", fingerprinted) is None
    db.previous_metrics["implementation_sha256"] = "e" * 64
    assert await catalog_command(db, authority, "checkpoint_stage", fingerprinted) == resumed
    assert await catalog_command(db, authority, "checkpoint_stage", {**fingerprinted, "implementation_sha256": "f" * 64}) is None
    db.previous_metrics = None
    assert await catalog_command(db, authority, "checkpoint_stage", {**identity, "source_hash": "d" * 64}) is None
    previous = IngestionAuthority(**{**vars(authority), "attempt_id": str(uuid.uuid4())})
    assert await catalog_command(db, previous, "checkpoint_stage", identity) is None
    db.recorded_dependencies = {"structure": "00000000-0000-0000-0000-000000000010"}
    assert await catalog_command(db, authority, "checkpoint_stage", identity) is None
    db.recorded_dependencies = None
    assert await catalog_command(db, authority, "checkpoint_stage", identity) is None
    # A cache miss must not authorize new model work when publication storage
    # is unavailable. Existing checkpoint and admission checks remain intact.
    product_storage.load_storage.side_effect = product_storage.unavailable()
    with pytest.raises(HTTPException) as error:
        await catalog_command(db, authority, "checkpoint_stage", {**identity, "source_hash": "d" * 64})
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "context_storage_unavailable"
