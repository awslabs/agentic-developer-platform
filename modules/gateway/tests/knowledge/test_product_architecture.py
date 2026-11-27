"""Architecture freshness is taken from the qualified structural publication."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from adp_platform_common.understanding import MAX_UNDERSTANDING_RECORDS

from src.knowledge import product_map


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 1307, MAX_UNDERSTANDING_RECORDS, MAX_UNDERSTANDING_RECORDS + 1])
async def test_map_exposes_publication_date_with_qualified_revision(monkeypatch, count):
    actor = SimpleNamespace(org_id="tenant", user_id="user")
    source = {
        "asset_id": "asset",
        "display_name": "example/repository",
        "product_source": {"name": "Repository"},
        "status": "complete",
        "metadata": {"context_plan": {"binding_generation": 2, "source_revision": "revision"}},
    }
    evidence = {"bucket": "bucket", "object_key": "object", "version_id": "version", "sha256": "hash", "start": 0, "end": 5}
    row = {
        "publication_id": "publication",
        "source_revision": "revision",
        "indexed_at": datetime(2026, 1, 2, tzinfo=UTC),
        "artifact_manifest": [evidence],
        "record_id": "file",
        "kind": "entity",
        "payload": {"type": "file", "file": "app.py"},
        "native_ref": {"tenant_id": "tenant", "product_id": "product", "source_id": "asset", "native_revision": "revision"},
        "evidence_refs": [evidence],
        "origin": "extracted",
        "coverage": {"status": "complete"},
    }

    def result(rows):
        value = MagicMock()
        value.mappings.return_value.all.return_value = rows
        return value

    rows = [{**row, "record_id": f"file-{index}"} for index in range(count)]
    context = SimpleNamespace(execute=AsyncMock(side_effect=[result([source]), result([{"publication_id": "publication"}]), result(rows)]))
    monkeypatch.setattr(product_map, "require_product_access", AsyncMock())
    monkeypatch.setattr(
        product_map,
        "current_grant",
        AsyncMock(return_value=SimpleNamespace(binding=SimpleNamespace(generation=2, observed={"source_revision": "revision"}))),
    )
    value = await product_map.read_product_map(context, object(), actor, "product")
    assert context.execute.call_args.args[1]["record_limit"] == MAX_UNDERSTANDING_RECORDS + 1
    if count > MAX_UNDERSTANDING_RECORDS:
        assert value["coverage"]["truncated"]
        assert "truncated" in value["coverage"]["omissions"]
        assert "unavailable_sources" not in value["coverage"]["omissions"]
    assert value["groups"][0]["name"] == "example/repository"
    assert value["groups"][0]["indexed_at"] == "2026-01-02T00:00:00+00:00"
    assert value["groups"][0]["analyzed_revision"] == "revision"
    assert "p.created_at AS indexed_at" in str(context.execute.call_args_list[2].args[0])
    assert value["components"][0]["file"] == "app.py"
    assert value["coverage"]["truncated"] == (count > 200)


@pytest.mark.asyncio
async def test_map_refuses_ambiguous_current_publications_without_scanning_records():
    result = MagicMock()
    result.mappings.return_value.all.return_value = [{"publication_id": "first"}, {"publication_id": "second"}]
    db = SimpleNamespace(execute=AsyncMock(return_value=result))
    rows, truncated = await product_map.map_record_window(db, {"tenant": "tenant", "product": "product", "asset": "asset"}, 200)
    assert rows == [] and truncated
    assert db.execute.await_count == 1
