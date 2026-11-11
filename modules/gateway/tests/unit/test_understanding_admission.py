"""Exercise exact-object validation and transaction ordering without cloud services."""

import hashlib
import io
import sys
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.knowledge import understanding_admission as admission


def authority():
    return SimpleNamespace(
        tenant_id="tenant-one",
        product_id="product-one",
        asset_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        product_source={"binding_generation": 2},
        permits_object=lambda key: key == "product-one/source/attempt/evidence",
    )


def payload(source):
    content = b"0123456789"
    key = "product-one/source/attempt/evidence"
    artifact = {"bucket": "fixture", "object_key": key, "version_id": "version-3", "sha256": hashlib.sha256(content).hexdigest()}
    return {
        "binding_generation": 2,
        "source_revision": "commit-3",
        "source_hash": "a" * 64,
        "producer": "structural",
        "producer_version": "1",
        "configuration_revision": 1,
        "artifacts": [artifact],
        "records": [
            {
                "record_id": "native-record",
                "kind": "entity",
                "record_revision": 1,
                "native_ref": {
                    "tenant_id": source.tenant_id,
                    "product_id": source.product_id,
                    "source_id": source.asset_id,
                    "native_id": "native-record",
                    "native_revision": "commit-3",
                },
                "payload": {"display_name": "same"},
                "evidence_refs": [{**artifact, "start": 1, "end": 5}],
                "origin": "extracted",
                "coverage": {"status": "complete"},
            }
        ],
    }


class Result:
    def __init__(self, first=None, all_rows=None):
        self.row = first
        self.rows = all_rows or []

    def first(self):
        return self.row

    def mappings(self):
        return self

    def all(self):
        return self.rows


def database(*, replay=None, records=None, active=None):
    async def execute(statement, params):
        sql = str(statement)
        if "FROM knowledge_assets" in sql:
            return Result(first=("asset",))
        if "artifact_manifest FROM understanding_publications" in sql:
            return Result(first=replay)
        if "FROM understanding_records WHERE publication_id" in sql:
            return Result(all_rows=records)
        if "AND state='current'" in sql:
            return Result(first=active)
        return Result()

    return SimpleNamespace(execute=AsyncMock(side_effect=execute))


@pytest.fixture
def verified(monkeypatch):
    monkeypatch.setattr(admission.product_storage, "load_storage", AsyncMock(return_value=SimpleNamespace(bucket="fixture")))
    monkeypatch.setattr(
        admission, "verified_objects", lambda source, storage, artifacts: {(item.bucket, item.object_key, item.version_id): 10 for item in artifacts}
    )


@pytest.mark.asyncio
async def test_admission_uses_native_scope_and_current_attempt_before_writing(verified):
    source = authority()
    db = database()
    receipt = await admission.admit(db, source, payload(source))
    assert uuid.UUID(receipt["publication_id"])
    commands = [str(call.args[0]) for call in db.execute.await_args_list]
    assert "ingestion_attempt_id=CAST(:attempt AS uuid)" in commands[0]
    assert commands.index(next(value for value in commands if "INSERT INTO understanding_publications" in value)) < commands.index(
        next(value for value in commands if "INSERT INTO understanding_records" in value)
    )
    candidate = payload(source)
    candidate["records"][0]["native_ref"]["product_id"] = "product-two"
    db.execute.reset_mock()
    with pytest.raises(HTTPException) as failure:
        await admission.admit(db, source, candidate)
    assert failure.value.status_code == 403
    db.execute.assert_not_awaited()
    candidate = payload(source)
    candidate["records"][0]["kind"] = "annotation"
    with pytest.raises(HTTPException) as failure:
        await admission.admit(db, source, candidate)
    assert failure.value.status_code == 422
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_replay_returns_original_receipt_and_rejects_changed_records(verified):
    source = authority()
    original = payload(source)
    publication_id = uuid.uuid4()
    recorded = original["records"][0]
    persisted = {
        "record_id": recorded["record_id"],
        "kind": recorded["kind"],
        "record_revision": recorded["record_revision"],
        "native_ref": recorded["native_ref"],
        "payload": recorded["payload"],
        "evidence_refs": recorded["evidence_refs"],
        "origin": recorded["origin"],
        "coverage": recorded["coverage"],
        "from_id": None,
        "to_id": None,
        "relation_type": None,
    }
    db = database(replay={"id": publication_id, "artifact_manifest": original["artifacts"]}, records=[persisted])
    assert (await admission.admit(db, source, original))["publication_id"] == str(publication_id)
    assert all("INSERT" not in str(call.args[0]) for call in db.execute.await_args_list)
    changed = payload(source)
    changed["records"][0]["payload"] = {"display_name": "different"}
    with pytest.raises(HTTPException) as failure:
        await admission.admit(db, source, changed)
    assert failure.value.status_code == 409


@pytest.mark.asyncio
async def test_current_attempt_can_replace_previous_attempt_in_same_generation(verified):
    source = authority()
    db = database(active={"id": uuid.uuid4(), "binding_generation": 2, "attempt_id": uuid.uuid4()})
    receipt = await admission.admit(db, source, payload(source))
    assert receipt["state"] == "admitted"
    assert any("SET state='superseded'" in str(call.args[0]) for call in db.execute.await_args_list)


@pytest.mark.asyncio
async def test_old_attempt_cannot_replace_current_publication(verified):
    source = authority()
    db = SimpleNamespace(execute=AsyncMock(return_value=Result()))
    with pytest.raises(HTTPException) as failure:
        await admission.admit(db, source, payload(source))
    assert failure.value.status_code == 403
    assert all("INSERT" not in str(call.args[0]) for call in db.execute.await_args_list)


@pytest.mark.asyncio
async def test_old_generation_cannot_replace_current_publication(verified):
    source = authority()
    db = database(active={"id": uuid.uuid4(), "binding_generation": 3, "attempt_id": source.attempt_id})
    with pytest.raises(HTTPException) as failure:
        await admission.admit(db, source, payload(source))
    assert failure.value.status_code == 409
    assert all("INSERT" not in str(call.args[0]) for call in db.execute.await_args_list)


@pytest.mark.asyncio
async def test_ingestion_command_uses_current_grant_and_commits_one_receipt(monkeypatch):
    from src.internal import ingestion_control_routes as control

    source = authority()
    source.asset_type = "repo"
    source.registered_only = True
    db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock(), scalar=AsyncMock(return_value=None))
    gateway = SimpleNamespace()
    authorize = AsyncMock(return_value=source)
    current = AsyncMock()
    publish = AsyncMock(return_value={"publication_id": "receipt-one", "state": "admitted"})
    monkeypatch.setattr(control, "authorize_ingestion", authorize)
    monkeypatch.setattr(control, "repository", AsyncMock(return_value=None))
    monkeypatch.setattr(admission, "admit", publish)
    monkeypatch.setattr(admission.product_storage, "configured", lambda: False)
    monkeypatch.setitem(sys.modules, "src.knowledge.product_sources", SimpleNamespace(current_grant=current))
    result = await control.ingestion_control(
        control.IngestionCommand(callback_grant="grant", operation="understanding.admit", arguments={"schema_version": 1}), db, gateway
    )
    assert result == {"result": {"publication_id": "receipt-one", "state": "admitted"}}
    authorize.assert_awaited_once_with("grant", db, terminal=True)
    current.assert_awaited_once_with(gateway, source.tenant_id, source.product_id, source.product_source)
    publish.assert_awaited_once_with(db, source, {"schema_version": 1})
    db.scalar.assert_awaited_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_disconnected_source_blocks_refresh_before_admission(monkeypatch):
    from src.internal import ingestion_control_routes as control

    source = authority()
    db = SimpleNamespace(commit=AsyncMock())
    publish = AsyncMock()
    monkeypatch.setattr(control, "authorize_ingestion", AsyncMock(return_value=source))
    monkeypatch.setattr(admission, "admit", publish)
    disconnected = AsyncMock(side_effect=HTTPException(503, "Source connection unavailable"))
    monkeypatch.setitem(sys.modules, "src.knowledge.product_sources", SimpleNamespace(current_grant=disconnected))
    with pytest.raises(HTTPException) as failure:
        await control.ingestion_control(
            control.IngestionCommand(callback_grant="grant", operation="understanding.admit", arguments={}), db, SimpleNamespace()
        )
    assert failure.value.status_code == 503
    disconnected.assert_awaited_once()
    publish.assert_not_awaited()
    db.commit.assert_not_awaited()


def test_version_and_digest_must_match_exact_object(monkeypatch):
    source = authority()
    storage = SimpleNamespace(bucket="fixture")
    artifact = SimpleNamespace(**payload(source)["artifacts"][0])
    body = b"0123456789"
    client = SimpleNamespace(get_object=lambda **kwargs: {"VersionId": "version-3", "Body": io.BytesIO(body)})
    monkeypatch.setattr(
        admission.product_storage, "read_session", lambda storage, key, version: (client, {"VersionId": version, "ContentLength": len(body)})
    )
    assert admission.verified_objects(source, storage, [artifact])[(artifact.bucket, artifact.object_key, artifact.version_id)] == 10
    client.get_object = lambda **kwargs: {"VersionId": "version-4", "Body": io.BytesIO(body)}
    with pytest.raises(HTTPException) as failure:
        admission.verified_objects(source, storage, [artifact])
    assert failure.value.status_code == 422
    client.get_object = lambda **kwargs: {"VersionId": "version-3", "Body": io.BytesIO(b"tampered")}
    with pytest.raises(HTTPException):
        admission.verified_objects(source, storage, [artifact])
    artifact.object_key = "product-two/source/attempt/evidence"
    with pytest.raises(HTTPException) as failure:
        admission.verified_objects(source, storage, [artifact])
    assert failure.value.status_code == 403
