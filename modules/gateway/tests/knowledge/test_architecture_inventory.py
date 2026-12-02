"""Module navigation must represent paths, not the first calls in file order."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from src.knowledge.architecture_inventory import directory_entries, inventory_window, validate_directory
from src.knowledge.product_map import MAP_ROWS, MAP_SCOPE_FROM, MAP_SCOPE_WHERE


def test_modules_include_application_code_before_maintenance_and_count_every_file():
    paths = [
        ".github/check.py",
        "modules/gateway/src/api.py",
        "modules/gateway/tests/test_api.py",
        "modules/agent-context/index.py",
        "README.md",
        "src/main.py",
    ]
    files = [{"file": path, "record_id": str(i)} for i, path in enumerate(paths)]
    entries, clipped = directory_entries(files, "")
    assert not clipped
    assert {e["path"]: e["file_count"] for e in entries} == {
        ".github": 1,
        "modules/gateway": 2,
        "modules/agent-context": 1,
        "README.md": 1,
        "src": 1,
    }
    assert entries[-1]["path"] == ".github"
    nested, clipped = directory_entries(files + [{"file": "modules/gateway-other/x.py", "record_id": "other"}], "modules/gateway")
    assert [e["path"] for e in nested] == ["modules/gateway/src", "modules/gateway/tests"]
    leaf, _ = directory_entries(files, "modules/gateway/src")
    assert leaf[0]["type"] == "file" and leaf[0]["path"] == "modules/gateway/src/api.py"


@pytest.mark.parametrize("path", ["../x", "/root", "a//b", "a/../b", "a\\b", "a\x00b"])
def test_directory_rejects_non_repository_paths(path):
    with pytest.raises(HTTPException) as error:
        validate_directory(path)
    assert error.value.status_code == 422


def result(rows):
    value = MagicMock()
    value.mappings.return_value.all.return_value = rows
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["foreign_product", "bad_evidence"])
async def test_inventory_refuses_unqualified_files_before_returning_names(fault):
    evidence = {"bucket": "b", "object_key": "o", "version_id": "v", "sha256": "a" * 64, "start": 0, "end": 10}
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                result([{"publication_id": "publication", "source_revision": "rev", "artifact_manifest": [evidence]}]),
                result(
                    [
                        {
                            "record_id": "foreign",
                            "file": "secret/module.py",
                            "evidence_refs": [{**evidence, "version_id": "unpublished"}] if fault == "bad_evidence" else [evidence],
                            "native_ref": {
                                "tenant_id": "tenant",
                                "product_id": "another-product" if fault == "foreign_product" else "product",
                                "source_id": "asset",
                                "native_revision": "rev",
                            },
                        }
                    ]
                ),
            ]
        )
    )
    rows, truncated, entries = await inventory_window(
        db, {"tenant": "tenant", "product": "product", "asset": "asset"}, 200, "", MAP_SCOPE_FROM, MAP_SCOPE_WHERE, MAP_ROWS
    )
    assert rows == entries == [] and truncated
    assert db.execute.await_count == 2


@pytest.mark.asyncio
async def test_inventory_does_not_read_records_from_ambiguous_publications():
    db = SimpleNamespace(execute=AsyncMock(return_value=result([{"publication_id": "a"}, {"publication_id": "b"}])))
    rows, truncated, entries = await inventory_window(
        db, {"tenant": "t", "product": "p", "asset": "a"}, 200, "", MAP_SCOPE_FROM, MAP_SCOPE_WHERE, MAP_ROWS
    )
    assert rows == entries == [] and truncated
    assert db.execute.await_count == 1


@pytest.mark.asyncio
async def test_overview_requires_product_access_before_reading_any_inventory(monkeypatch):
    from src.knowledge import product_map

    denied = AsyncMock(side_effect=HTTPException(403, "Product access required"))
    monkeypatch.setattr(product_map, "require_product_access", denied)
    db = SimpleNamespace(execute=AsyncMock())
    with pytest.raises(HTTPException) as error:
        await product_map.read_product_map(db, object(), SimpleNamespace(org_id="tenant"), "product", overview=True)
    assert error.value.status_code == 403
    db.execute.assert_not_awaited()
