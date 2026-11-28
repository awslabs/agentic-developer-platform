"""Real storage: a guide can gain structure without replacing immutable evidence."""

from copy import deepcopy
from types import SimpleNamespace
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from .test_understanding_pages import paged_db  # noqa: F401
from .test_product_understanding_store import understanding_database  # noqa: F401


@pytest.mark.asyncio
async def test_guide_gains_structure_at_same_source_and_configuration(paged_db, monkeypatch):  # noqa: F811
    from src.knowledge import understanding_admission as admission

    db, connection = paged_db
    asset, attempt, structure = (str(uuid.uuid4()) for _ in range(3))
    connection.execute(text("""INSERT INTO knowledge_assets
        (id, tenant_id, product_id, status, ingestion_attempt_id)
        VALUES (CAST(:asset AS uuid), 'tenant', 'product', 'indexing', CAST(:attempt AS uuid))"""),
        {"asset": asset, "attempt": attempt})
    authority = SimpleNamespace(asset_id=asset, attempt_id=attempt, tenant_id="tenant", product_id="product",
                                product_source={"binding_generation": 1})

    async def storage(*args):
        return SimpleNamespace(bucket="bucket")

    monkeypatch.setattr(admission.product_storage, "load_storage", storage)
    monkeypatch.setattr(admission, "verified_objects", lambda *args: {("bucket", "source", "v1"): 10})
    artifact = {"bucket": "bucket", "object_key": "source", "version_id": "v1", "sha256": "c" * 64}
    body = {"binding_generation": 1, "source_revision": "revision", "source_hash": "a" * 64,
            "producer": "documentation", "producer_version": "v1", "configuration_revision": 3,
            "artifacts": [artifact], "records": [{
                "record_id": "guide", "kind": "item", "record_revision": 1,
                "native_ref": {"tenant_id": "tenant", "product_id": "product", "source_id": asset,
                               "native_id": "guide", "native_revision": "revision"},
                "payload": {"body": "Source-backed explanation", "dependencies": {}},
                "evidence_refs": [{**artifact, "start": 0, "end": 10}], "origin": "documented", "coverage": {},
            }]}
    first = await admission.admit(db, authority, body)
    assert await admission.admit(db, authority, body) == first
    connection.execute(text("""INSERT INTO understanding_publications
        (id, tenant_id, product_id, asset_id, binding_generation, source_revision, source_hash,
         producer, producer_version, configuration_revision, attempt_id, state, artifact_manifest)
        VALUES (CAST(:id AS uuid), 'tenant', 'product', CAST(:asset AS uuid), 1, 'revision', :hash,
                'structure', 'v1', 3, CAST(:attempt AS uuid), 'current', '[]')"""),
        {"id": structure, "asset": asset, "attempt": attempt, "hash": "a" * 64})
    with pytest.raises(HTTPException) as stale:
        await admission.admit(db, authority, body)
    assert stale.value.status_code == 409
    updated = deepcopy(body)
    updated["records"][0]["payload"]["dependencies"] = {"structure": structure}
    second = await admission.admit(db, authority, updated)
    assert first["publication_id"] != second["publication_id"]
    assert await admission.admit(db, authority, updated) == second
    publications = connection.execute(text("""SELECT state, dependencies FROM understanding_publications
        WHERE asset_id=CAST(:asset AS uuid) AND producer='documentation' ORDER BY state"""), {"asset": asset}).all()
    assert publications == [("current", {"structure": structure}), ("superseded", {})]
    original = connection.scalar(text("SELECT payload FROM understanding_records WHERE publication_id=CAST(:id AS uuid)"),
                                 {"id": first["publication_id"]})
    assert original == body["records"][0]["payload"]
    changed = deepcopy(updated)
    changed["records"][0]["payload"]["body"] = "Different answer at the same input identity"
    with pytest.raises(HTTPException) as collision:
        await admission.admit(db, authority, changed)
    assert collision.value.status_code == 409
    regenerated = deepcopy(updated)
    regenerated["records"][0]["payload"].update(implementation_sha256="e" * 64, body="Updated source-backed workflow")
    third = await admission.admit(db, authority, regenerated)
    assert third["publication_id"] != second["publication_id"]
    assert await admission.admit(db, authority, regenerated) == third
    assert connection.scalar(text("SELECT id::text FROM understanding_publications WHERE producer='structure' AND state='current'")) == structure
    assert connection.scalar(text("SELECT dependencies FROM understanding_publications WHERE producer='documentation' AND state='current'")) == {
        "structure": structure, "documentation_implementation": "e" * 64,
    }
    changed_implementation = deepcopy(regenerated)
    changed_implementation["records"][0]["payload"]["body"] = "Conflicting text at the same generator identity"
    with pytest.raises(HTTPException) as same_generator_collision:
        await admission.admit(db, authority, changed_implementation)
    assert same_generator_collision.value.status_code == 409
    for fingerprint in ("invalid", {}, 1):
        invalid_generator = deepcopy(regenerated)
        invalid_generator["records"][0]["payload"]["implementation_sha256"] = fingerprint
        with pytest.raises(HTTPException) as invalid:
            await admission.admit(db, authority, invalid_generator)
        assert invalid.value.status_code == 422
    inconsistent = deepcopy(regenerated)
    another = deepcopy(inconsistent["records"][0])
    another["record_id"] = "guide-2"
    another["payload"]["implementation_sha256"] = "f" * 64
    inconsistent["records"].append(another)
    with pytest.raises(HTTPException) as inconsistent_generator:
        await admission.admit(db, authority, inconsistent)
    assert inconsistent_generator.value.status_code == 422
    for dependencies in ({"structure": str(uuid.uuid4())}, {"other": structure}, {"structure": structure, "other": "x"}):
        changed = deepcopy(updated)
        changed["records"][0]["payload"]["dependencies"] = dependencies
        with pytest.raises(HTTPException) as invalid:
            await admission.admit(db, authority, changed)
        assert invalid.value.status_code in {409, 422}


def test_migration_retains_an_existing_guide_dependency(paged_db, monkeypatch):  # noqa: F811
    import importlib.util
    import json
    from pathlib import Path

    _, connection = paged_db
    # Recreate the pre-upgrade schema within this test's rolled-back transaction.
    connection.execute(text("DROP INDEX uq_understanding_published_identity"))
    connection.execute(text("ALTER TABLE understanding_publications DROP COLUMN dependencies"))
    connection.execute(text("""CREATE UNIQUE INDEX uq_understanding_published_identity
        ON understanding_publications (tenant_id, product_id, source_key, binding_generation,
          source_revision, source_hash, producer, producer_version, configuration_revision)
        WHERE state!='staging'"""))
    asset, attempt, publication, structure = (str(uuid.uuid4()) for _ in range(4))
    connection.execute(text("INSERT INTO knowledge_assets (id, tenant_id, product_id) VALUES (CAST(:id AS uuid), 'tenant', 'product')"), {"id": asset})
    connection.execute(text("""INSERT INTO understanding_publications
        (id, tenant_id, product_id, asset_id, binding_generation, source_revision, source_hash,
         producer, producer_version, configuration_revision, attempt_id, state, artifact_manifest)
        VALUES (CAST(:id AS uuid), 'tenant', 'product', CAST(:asset AS uuid), 1, 'revision', :hash,
                'documentation', 'v1', 3, CAST(:attempt AS uuid), 'current', '[]')"""),
        {"id": publication, "asset": asset, "attempt": attempt, "hash": "a" * 64})
    payload = {"dependencies": {"structure": structure}, "body": "Retained explanation"}
    connection.execute(text("""INSERT INTO understanding_records
        (publication_id, record_id, kind, record_revision, native_ref, payload, evidence_refs, origin, coverage)
        VALUES (CAST(:id AS uuid), 'guide', 'item', 1, '{}', CAST(:payload AS jsonb), '[]', 'documented', '{}')"""),
        {"id": publication, "payload": json.dumps(payload)})
    path = Path(__file__).resolve().parents[2] / "alembic/versions/023_guide_dependency_identity.py"
    spec = importlib.util.spec_from_file_location("guide_dependency_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    monkeypatch.setattr(migration, "op", SimpleNamespace(execute=lambda sql: connection.execute(text(sql))))
    migration.upgrade()
    assert connection.scalar(text("SELECT dependencies FROM understanding_publications WHERE id=CAST(:id AS uuid)"),
                             {"id": publication}) == payload["dependencies"]
    assert connection.scalar(text("SELECT payload FROM understanding_records WHERE publication_id=CAST(:id AS uuid)"),
                             {"id": publication}) == payload
