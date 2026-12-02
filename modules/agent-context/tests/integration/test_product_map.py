"""SCN-01–04: independent Product architecture identity and boundary fixtures."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

PRODUCT = "11111111-1111-4111-8111-111111111111"
SOURCE = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"


@pytest.fixture
def product_map(monkeypatch):
    # A wave runs each selector in a fresh process, without other Gateway tests
    # first importing authentication with their synthetic key.
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "synthetic-product-map-test-key-only")
    from src.knowledge import product_map

    return product_map


def publication(source=SOURCE, revision="rev-a", *, name="same-name", partial=False):
    def record(record_id, kind, *, from_id=None, to_id=None):
        payload = {
            "type": "symbol",
            "name": "start" if record_id == "a" else "finish",
            "file": "src/service.py",
            "line": 2,
        }
        return {
            "publication_id": "published-" + source,
            "indexed_at": datetime(2026, 1, 1, tzinfo=UTC),
            "source_revision": revision,
            "artifact_manifest": [
                {
                    "bucket": "test",
                    "object_key": "test/file",
                    "version_id": "v1",
                    "sha256": "a" * 64,
                }
            ],
            "record_id": record_id,
            "kind": kind,
            "native_ref": {
                "tenant_id": "tenant-one",
                "product_id": PRODUCT,
                "source_id": source,
                "native_revision": revision,
            },
            "payload": payload,
            "evidence_refs": [
                {
                    "bucket": "test",
                    "object_key": "test/file",
                    "version_id": "v1",
                    "sha256": "a" * 64,
                    "start": 0,
                    "end": 3,
                }
            ],
            "origin": "extracted",
            "coverage": {"status": "partial" if partial else "complete"},
            "from_id": from_id,
            "to_id": to_id,
            "relation_type": "calls" if kind == "edge" else None,
        }

    return {
        "asset_id": source,
        "name": name,
        "source_revision": revision,
        "publication_id": "published-" + source,
        "coverage": {"status": "partial" if partial else "complete"},
        "records": [
            record("a", "entity"),
            record("b", "entity"),
            record("edge", "edge", from_id="a", to_id="b"),
        ],
    }


def test_ui_and_agent_share_map_identity(product_map):
    result = product_map.group_map(PRODUCT, [publication()])
    assert result["schema_version"] == 1
    assert result["groups"][0]["id"] == f"repository:{SOURCE}"
    assert [component["id"] for component in result["components"]] == [f"{SOURCE}:a", f"{SOURCE}:b"]
    assert result["edges"][0]["from_id"] == result["components"][0]["id"]
    assert result["edges"][0]["to_id"] == result["components"][1]["id"]
    assert result["components"][0]["responsibility"] == "Defines start in src/service.py"
    assert result["components"][0]["evidence_refs"][0]["version_id"] == "v1"
    assert result["coverage"]["analyzed_revisions"] == ["rev-a"]


@pytest.mark.asyncio
async def test_http_and_understand_map_share_one_read_model(monkeypatch, product_map):
    import json

    from fastapi import Response
    from src.internal import tools_product_map

    actor = SimpleNamespace(org_id="tenant-one")
    architecture = product_map.group_map(PRODUCT, [publication()])
    reader = AsyncMock(return_value=architecture)
    monkeypatch.setattr(product_map, "read_product_map", reader)
    await product_map.get_product_map(
        PRODUCT, Response(), context_db=object(), gateway_db=object(), actor=actor
    )
    assert reader.await_args.args[-1] == PRODUCT
    monkeypatch.setattr(tools_product_map, "read_product_map", reader)
    monkeypatch.setattr(tools_product_map, "stored_product_actor", AsyncMock(return_value=actor))

    async def context_session():
        yield object()

    monkeypatch.setattr(tools_product_map, "get_agent_context_db", context_session)
    mediated = await tools_product_map.execute(
        {"product_id": PRODUCT, "view": "map"},
        {"user_id": "member", "tenant_id": "tenant-one"},
        object(),
    )
    assert json.loads(mediated["content"][0]["text"]) == architecture


def test_accessible_navigation_and_product_switch(product_map):
    result = product_map.group_map(PRODUCT, [publication()])
    assert result["components"][0]["group_id"] == result["groups"][0]["id"]
    assert all(edge["relation_type"] == "calls" for edge in result["edges"])


def test_graph_disabled_partial_and_truncated_map(product_map):
    result = product_map.group_map(
        PRODUCT, [publication(partial=True), publication(OTHER, "rev-b")], max_nodes=1
    )
    assert result["components"] and result["edges"] == []
    assert result["coverage"]["status"] == "partial"
    assert result["coverage"]["truncated"] is True
    assert result["coverage"]["analyzed_revisions"] == ["rev-a", "rev-b"]
    assert set(result["coverage"]["omissions"]) == {
        "source_partial",
        "mixed_revisions",
        "truncated",
    }


def test_qualified_joins_and_hidden_sources(product_map):
    result = product_map.group_map(PRODUCT, [publication(), publication(OTHER)])
    assert len(result["components"]) == 4
    assert len(result["edges"]) == 2
    assert result["edges"][0]["from_id"] != result["edges"][1]["from_id"]
    hidden = product_map.group_map(PRODUCT, [publication()])
    assert OTHER not in str(hidden)


@pytest.mark.asyncio
async def test_map_filters_revoked_sources_before_assembly(monkeypatch, product_map):
    actor = SimpleNamespace(org_id="tenant-one")
    monkeypatch.setattr(product_map, "require_product_access", AsyncMock())
    source = {
        "asset_id": SOURCE,
        "product_source": {"name": "one"},
        "status": "complete",
        "metadata": {"context_plan": {"binding_generation": 1, "source_revision": "rev-a"}},
    }
    hidden = {**source, "asset_id": OTHER, "product_source": {"name": "hidden"}}

    class Context:
        async def execute(self, statement, params):
            if "FROM knowledge_assets WHERE" in str(statement):
                return SimpleNamespace(
                    mappings=lambda: SimpleNamespace(all=lambda: [source, hidden])
                )
            assert params["asset"] == SOURCE
            rows = publication()["records"]
            if str(statement).startswith("SELECT p.id::text AS publication_id "):
                rows = [{"publication_id": publication()["publication_id"]}]
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))

    async def grant(db, tenant, product, selected, *, lock):
        assert lock and tenant == actor.org_id and product == PRODUCT
        if selected["name"] == "hidden":
            raise HTTPException(404)
        return SimpleNamespace(
            binding=SimpleNamespace(generation=1, observed={"source_revision": "rev-a"})
        )

    monkeypatch.setattr(product_map, "current_grant", grant)
    result = await product_map.read_product_map(Context(), object(), actor, PRODUCT)
    assert result["components"] and OTHER not in str(result)
    assert result["groups"][0]["indexed_at"] == "2026-01-01T00:00:00+00:00"
    assert result["coverage"]["status"] == "partial"
    assert result["coverage"]["omissions"] == ["unavailable_sources"]
