"""Storage contract assertions; DB-backed cases require an existing isolated test DSN."""

import asyncio
import hashlib
import importlib.util
import json
import os
import sys
import uuid
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def gateway_source_path(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "gateway"))


@pytest.fixture(scope="module")
def understanding_database(tmp_path_factory):
    dsn = os.environ.get("ADP_UNDERSTANDING_TEST_DSN")
    server = None
    if not dsn:
        pgserver = pytest.importorskip("pgserver", reason="test-only PostgreSQL fixture needs Python 3.12 or an existing test DSN")
        server = pgserver.get_server(str(tmp_path_factory.mktemp("understanding-pg")))
        dsn = server.get_uri()
    psycopg2 = pytest.importorskip("psycopg2")
    schema = "understanding_" + uuid.uuid4().hex
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
            cursor.execute(f'SET search_path TO "{schema}"')
            cursor.execute("""CREATE TABLE knowledge_assets (
                id uuid PRIMARY KEY, tenant_id text, product_id text, status text NOT NULL DEFAULT 'complete',
                ingestion_attempt_id uuid, refresh_enabled boolean,
                asset_type text NOT NULL DEFAULT 'doc')""")
            cursor.execute("""CREATE TABLE l5_contribution_records (
                record_key varchar(256) PRIMARY KEY, document jsonb NOT NULL, revision bigint NOT NULL)""")
        versions = Path(__file__).resolve().parents[2] / "alembic" / "versions"
        class LocalOperations:
            def execute(self, statement):
                with conn.cursor() as cursor:
                    cursor.execute(statement)

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setitem(sys.modules, "alembic", SimpleNamespace(op=LocalOperations()))
            for name in ("018_product_context_storage", "019_product_understanding", "021_understanding_pages", "023_guide_dependency_identity"):
                spec = importlib.util.spec_from_file_location(name, versions / f"{name}.py")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                module.upgrade()
        yield conn
    finally:
        with conn.cursor() as cursor:
            cursor.execute("SET search_path TO public")
            cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        conn.close()
        if server:
            server.cleanup()


def test_qualified_identity_and_evidence(understanding_database):
    psycopg2 = pytest.importorskip("psycopg2")
    conn = understanding_database
    asset_id, foreign_asset_id = uuid.uuid4(), uuid.uuid4()
    with conn.cursor() as cursor:
        cursor.execute("""INSERT INTO knowledge_assets (id, tenant_id, product_id) VALUES
            (%s, 'tenant-one', 'product-one'), (%s, 'tenant-two', 'product-two')""",
            (str(asset_id), str(foreign_asset_id)))
        for product, tenant, asset, producer, revision, native_id in (
            ("product-one", "tenant-one", asset_id, "adapter-a", "r1", "symbol-a"),
            ("product-one", "tenant-one", asset_id, "adapter-b", "r2", "symbol-b"),
            ("product-two", "tenant-two", foreign_asset_id, "adapter-a", "r1", "symbol-a"),
        ):
            cursor.execute("""INSERT INTO understanding_publications
                (id, tenant_id, product_id, asset_id, binding_generation, source_revision,
                 source_hash, producer, producer_version, configuration_revision, attempt_id,
                 state, artifact_manifest) VALUES
                (%s, %s, %s, %s, 1, %s, %s, %s, '1', 1, %s,
                 'current', '[{"version_id":"version-1"}]') RETURNING id""",
                (str(uuid.uuid4()), tenant, product, str(asset), revision,
                 "a" * 64, producer, str(uuid.uuid4())))
            publication_id = cursor.fetchone()[0]
            cursor.execute("""INSERT INTO understanding_records
                (publication_id, record_id, kind, record_revision, native_ref, payload,
                 evidence_refs, origin, coverage)
                VALUES (%s, %s, 'entity', 1, %s::jsonb, '{"display_name":"same"}',
                        '[{"version_id":"version-1","start":3,"end":8}]',
                        'extracted', '{}')""",
                (str(publication_id), native_id,
                 f'{{"source_id":"{asset}","native_revision":"{revision}"}}'))
        cursor.execute("""SELECT p.product_id, r.record_id, r.native_ref->>'native_revision',
            payload->>'display_name', evidence_refs->0->>'version_id'
            FROM understanding_records r JOIN understanding_publications p ON p.id=r.publication_id
            ORDER BY p.product_id, r.record_id""")
        assert cursor.fetchall() == [
            ("product-one", "symbol-a", "r1", "same", "version-1"),
            ("product-one", "symbol-b", "r2", "same", "version-1"),
            ("product-two", "symbol-a", "r1", "same", "version-1"),
        ]
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            cursor.execute("""INSERT INTO understanding_publications
                (id, tenant_id, product_id, asset_id, binding_generation, source_revision,
                 source_hash, producer, producer_version, configuration_revision, attempt_id,
                 state, artifact_manifest) VALUES
                (%s, 'tenant-one', 'product-one', %s, 1, 'r1', %s, 'foreign', '1', 1, %s,
                 'current', '[]')""",
                (str(uuid.uuid4()), str(foreign_asset_id), "a" * 64, str(uuid.uuid4())))


async def concurrent_l5_admissions(conn, run, publication, body, tenant_id, product_id):
    import psycopg2
    from sqlalchemy import create_engine, text
    from src.knowledge.understanding_l5 import admit

    with conn.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
    engine = create_engine(
        "postgresql+psycopg2://",
        creator=lambda: psycopg2.connect(conn.dsn, options=f"-csearch_path={schema} -cstatement_timeout=10000"),
    )
    checked_publication = asyncio.Event()
    release_first = asyncio.Event()

    class AdmissionDatabase:
        def __init__(self, connection, *, pause=False):
            self.connection = connection
            self.pause = pause

        async def execute(self, statement, params):
            result = await asyncio.to_thread(self.connection.execute, statement, params)
            if self.pause and "SELECT id FROM understanding_publications" in str(statement):
                checked_publication.set()
                await release_first.wait()
            return result

    async def publish(connection, database):
        try:
            result = await admit(database, run, publication, body, tenant_id, product_id)
            await asyncio.to_thread(connection.commit)
            return result
        except Exception:
            await asyncio.to_thread(connection.rollback)
            raise

    try:
        with engine.connect() as first_connection, engine.connect() as second_connection:
            first_pid = first_connection.scalar(text("SELECT pg_backend_pid()"))
            second_pid = second_connection.scalar(text("SELECT pg_backend_pid()"))
            tasks = [asyncio.create_task(publish(first_connection, AdmissionDatabase(first_connection, pause=True)))]
            try:
                await asyncio.wait_for(checked_publication.wait(), timeout=5)
                second = asyncio.create_task(publish(second_connection, AdmissionDatabase(second_connection)))
                tasks.append(second)

                async def second_has_contended():
                    while not second.done():
                        with conn.cursor() as cursor:
                            cursor.execute("SELECT pg_blocking_pids(%s)", (second_pid,))
                            if first_pid in cursor.fetchone()[0]:
                                return
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(second_has_contended(), timeout=5)
            finally:
                release_first.set()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            assert all(isinstance(result, dict) for result in results), results
            assert results[0] == results[1]
            with conn.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM understanding_publications WHERE l5_record_key=%s",
                               (body.records[0].native_ref.source_id,))
                assert cursor.fetchone()[0] == 1
            return results[0]
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
async def test_qualified_l5_provenance_and_evidence(understanding_database, concurrent):
    from adp_platform_common.l5_contributions.contract import canonical, digest, storage_key
    from adp_platform_common.l5_contributions.engine import Consumer
    from adp_platform_common.understanding import L5UnderstandingAdmission
    from fastapi import HTTPException
    from sqlalchemy.dialects import postgresql
    from src.knowledge.understanding_l5 import admit
    from door.acl import CallerPrincipal
    from door.understanding import read_l5_record

    conn = understanding_database

    class Result:
        def __init__(self, cursor):
            self.rows = [] if not cursor.description else [
                dict(zip([column.name for column in cursor.description], row)) for row in cursor.fetchall()
            ]

        def mappings(self):
            return self

        def first(self):
            return self.rows[0] if self.rows else None

        def all(self):
            return self.rows

    class Database:
        async def execute(self, statement, params):
            compiled = statement.compile(dialect=postgresql.dialect(paramstyle="pyformat"))
            with conn.cursor() as cursor:
                cursor.execute(str(compiled), {key: str(value) if isinstance(value, uuid.UUID) else value
                                               for key, value in {**compiled.params, **params}.items()})
                return Result(cursor)

    db = Database()
    receipts = []
    try:
        for tenant_id, product_id, revision in (("tenant-one", "product-one", "v1"),
                                                 ("tenant-one", "product-one", "v2"),
                                                 ("tenant-two", "product-two", "v1")):
            run_id, contribution_id = str(uuid.uuid4()), str(uuid.uuid4())
            scope = {"tenant_id": tenant_id, "product_id": product_id, "project_id": "project-one",
                     "relationship_revision": "1", "owner_id": "owner", "visibility": "private"}
            result_ref = {"tenant_id": tenant_id, "project_id": "project-one", "record_type": "security_result",
                          "source_connection_id": "connection-one", "record_id": "native-result",
                          "record_revision": revision}
            payload = {"schema_version": "1.0", "kind": "security_result", "scope": scope,
                       "result_ref": result_ref, "contribution_id": contribution_id, "run_id": run_id,
                       "claims": [{"display_name": "identical"}], "evidence": []}
            contribution_hash = digest(payload)
            key = storage_key(scope, result_ref, "product-context", "1.0")
            native = {"scope": scope, "result_ref": result_ref, "destination": "product-context",
                      "contribution_id": contribution_id, "contribution_hash": contribution_hash,
                      "run_id": run_id, "kind": "security_result", "watermark": 0, "payload": payload}
            native["receipt"] = Consumer._receipt(native)
            with conn.cursor() as cursor:
                cursor.execute("""INSERT INTO l5_contribution_records (record_key, document, revision)
                    VALUES (%s, %s::jsonb, 1)""", (key, json.dumps(native)))
            run = SimpleNamespace(tenant_id=tenant_id, product_id=product_id, run_id=run_id,
                                  binding_generation=1, configuration_revision=1)
            publication = SimpleNamespace(payload=payload, destination="product-context", schema_version="1.0",
                                          publication_id=contribution_id, contribution_hash=contribution_hash)
            candidate = {"contribution_id": contribution_id, "records": [{
                "record_id": "item-" + revision, "kind": "item", "record_revision": 1,
                "native_ref": {"tenant_id": tenant_id, "product_id": product_id, "source_id": key,
                               "native_id": "native-result", "native_revision": revision},
                "payload": {"display_name": "identical"},
                "evidence_refs": [{"record_key": key, "record_revision": revision,
                                   "receipt_id": native["receipt"]["receipt_id"],
                                   "contribution_hash": contribution_hash, "start": 0, "end": len(canonical(payload))}],
                "origin": "documented", "coverage": {"status": "complete"},
            }]}
            candidate["records"].append({**deepcopy(candidate["records"][0]),
                "record_id": "edge-" + revision, "kind": "edge", "payload": {},
                "from_id": "entity-a", "to_id": "entity-b", "relation_type": "calls"})
            body = L5UnderstandingAdmission.model_validate(candidate)
            if concurrent:
                receipt = await concurrent_l5_admissions(conn, run, publication, body, tenant_id, product_id)
            else:
                receipt = await admit(db, run, publication, body, tenant_id, product_id)
            receipts.append((receipt["publication_id"], key))
            assert await admit(db, run, publication, body, tenant_id, product_id) == receipt
            with conn.cursor() as cursor:
                cursor.execute("""SELECT p.product_id, p.source_revision, p.source_hash,
                    p.artifact_manifest, r.native_ref, r.evidence_refs, r.payload
                    FROM understanding_publications p JOIN understanding_records r ON r.publication_id=p.id
                    WHERE p.id=%s AND r.kind='item'""", (receipt["publication_id"],))
                stored_product, stored_revision, stored_hash, manifest, native_ref, evidence, stored_payload = cursor.fetchone()
            assert (stored_product, stored_revision, stored_hash) == (product_id, revision, contribution_hash)
            assert stored_payload == {"display_name": "identical"}
            assert native_ref["source_id"] == manifest[0]["record_key"] == evidence[0]["record_key"] == key
            assert evidence[0]["receipt_id"] == manifest[0]["receipt_id"] == native["receipt"]["receipt_id"]
            assert evidence[0]["end"] == len(canonical(native["payload"]))
            principal = CallerPrincipal(github_login="member", tenant_id=tenant_id, product_id=product_id,
                                        owner_sub="member", run_bound=True)
            pool = SimpleNamespace(getconn=lambda: conn, putconn=lambda connection: None)
            source = {"record_key": key, "binding_generation": 1, "configuration_revision": 1,
                      "contribution_hash": contribution_hash}
            result = read_l5_record(pool, principal, product_id, key, "item-" + revision, source)
            assert result["payload"] == {"display_name": "identical"}
            assert result["evidence_refs"][0]["record_revision"] == revision
            edge = read_l5_record(pool, principal, product_id, key, "edge-" + revision, source)
            assert edge["kind"] == "edge" and edge["payload"] == {}
            assert (edge["from_id"], edge["to_id"], edge["relation_type"]) == ("entity-a", "entity-b", "calls")
            with conn.cursor() as cursor:
                cursor.execute("UPDATE l5_contribution_records SET revision=revision+1 WHERE record_key=%s", (key,))
            assert read_l5_record(pool, principal, product_id, key, "item-" + revision, source)["record_id"] == "item-" + revision
            other = replace(principal, tenant_id="tenant-other")
            with pytest.raises(HTTPException) as crossed:
                read_l5_record(pool, other, product_id, key, "item-" + revision, source)
            assert crossed.value.status_code == 404
            with pytest.raises(HTTPException) as stale_binding:
                read_l5_record(pool, principal, product_id, key, "item-" + revision,
                               {**source, "binding_generation": 2})
            assert stale_binding.value.status_code == 404
            candidate["records"][0]["evidence_refs"][0]["end"] += 1
            with pytest.raises(HTTPException) as invalid:
                await admit(db, run, publication, L5UnderstandingAdmission.model_validate(candidate), tenant_id, product_id)
            assert invalid.value.status_code == 422
            candidate["records"][0]["evidence_refs"][0]["end"] -= 1
            native["receipt"]["receipt_id"] = "forged-receipt"
            with conn.cursor() as cursor:
                cursor.execute("UPDATE l5_contribution_records SET document=%s::jsonb WHERE record_key=%s",
                               (json.dumps(native), key))
            with pytest.raises(HTTPException) as forged:
                await admit(db, run, publication, L5UnderstandingAdmission.model_validate(candidate), tenant_id, product_id)
            assert forged.value.status_code == 404
            with pytest.raises(HTTPException) as forged_read:
                read_l5_record(pool, principal, product_id, key, "item-" + revision, source)
            assert forged_read.value.status_code == 404
            native["receipt"]["receipt_id"] = evidence[0]["receipt_id"]
            native["watermark"] = 1
            with conn.cursor() as cursor:
                cursor.execute("UPDATE l5_contribution_records SET document=%s::jsonb, revision=revision+1 WHERE record_key=%s",
                               (json.dumps(native), key))
            with pytest.raises(HTTPException) as invalidated:
                read_l5_record(pool, principal, product_id, key, "item-" + revision, source)
            assert invalidated.value.status_code == 404
        assert len({key for _, key in receipts}) == 3
        with conn.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM understanding_publications WHERE id = ANY(%s::uuid[])",
                           ([publication_id for publication_id, _ in receipts],))
            assert cursor.fetchone()[0] == 3
    finally:
        with conn.cursor() as cursor:
            for publication_id, key in receipts:
                cursor.execute("DELETE FROM understanding_records WHERE publication_id=%s", (publication_id,))
                cursor.execute("DELETE FROM understanding_publications WHERE id=%s", (publication_id,))
                cursor.execute("DELETE FROM l5_contribution_records WHERE record_key=%s", (key,))


@pytest.mark.asyncio
async def test_replay_late_attempt_and_pending_artifact(understanding_database, monkeypatch):
    from fastapi import HTTPException
    from sqlalchemy.dialects import postgresql
    from src.knowledge import understanding_admission as admission

    from door.acl import CallerPrincipal
    from door.understanding import read_record

    conn = understanding_database
    asset_id, attempt_id = str(uuid.uuid4()), str(uuid.uuid4())
    with conn.cursor() as cursor:
        cursor.execute("""INSERT INTO knowledge_assets (id, tenant_id, product_id)
            VALUES (%s, 'tenant-one', 'product-one')""", (asset_id,))
        cursor.execute("UPDATE knowledge_assets SET ingestion_attempt_id=%s WHERE id=%s", (attempt_id, asset_id))

    class Result:
        def __init__(self, cursor):
            self.rows = [] if not cursor.description else [
                dict(zip([column.name for column in cursor.description], row)) for row in cursor.fetchall()
            ]

        def first(self):
            return self.rows[0] if self.rows else None

        def mappings(self):
            return self

        def all(self):
            return self.rows

    class ContextDatabase:
        async def execute(self, statement, params):
            compiled = statement.compile(dialect=postgresql.dialect(paramstyle="pyformat"))
            with conn.cursor() as cursor:
                cursor.execute(str(compiled), {key: str(value) if isinstance(value, uuid.UUID) else value
                                               for key, value in {**compiled.params, **params}.items()})
                return Result(cursor)

    source = SimpleNamespace(tenant_id="tenant-one", product_id="product-one", asset_id=asset_id,
                             attempt_id=attempt_id, product_source={"binding_generation": 1})
    object_key = f"tenants/tenant-one/products/product-one/assets/{asset_id}/attempts/{attempt_id}/facts.json"
    artifact = {"bucket": "fixture", "object_key": object_key, "version_id": "v1", "sha256": "a" * 64}
    candidate = {
        "binding_generation": 1, "source_revision": "commit-one", "source_hash": "a" * 64,
        "producer": "structural", "producer_version": "1", "configuration_revision": 1,
        "artifacts": [artifact],
        "records": [{"record_id": "symbol-one", "kind": "item", "record_revision": 1,
                     "native_ref": {"tenant_id": "tenant-one", "product_id": "product-one",
                                    "source_id": asset_id, "native_id": "symbol-one",
                                    "native_revision": "commit-one"},
                     "payload": {"display_name": "shared-name"},
                     "evidence_refs": [{**artifact, "start": 0, "end": 3}],
                     "origin": "extracted", "coverage": {"status": "complete"}}],
    }
    candidate["records"].append({**deepcopy(candidate["records"][0]),
        "record_id": "edge-one", "kind": "edge", "payload": {},
        "from_id": "entity-a", "to_id": "entity-b", "relation_type": "calls"})
    async def storage(*args):
        return SimpleNamespace(bucket="fixture")

    monkeypatch.setattr(admission.product_storage, "load_storage", storage)
    db = ContextDatabase()
    def interrupted(*args):
        raise HTTPException(422, "Uploaded object has no admitted digest")

    monkeypatch.setattr(admission, "verified_objects", interrupted)
    with pytest.raises(HTTPException) as failure:
        await admission.admit(db, source, candidate)
    assert failure.value.status_code == 422
    with conn.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM understanding_publications WHERE asset_id=%s", (asset_id,))
        assert cursor.fetchone()[0] == 0

    monkeypatch.setattr(admission, "verified_objects", lambda *args: {(artifact["bucket"], object_key, "v1"): 10})
    observer = pytest.importorskip("psycopg2").connect(conn.dsn)
    try:
        observer.autocommit = True
        pool = SimpleNamespace(getconn=lambda: observer, putconn=lambda connection: None)
        acl = SimpleNamespace(get_allowed_product_assets=lambda principal, ids: {asset_id: attempt_id})
        caller = CallerPrincipal(github_login="member", tenant_id="tenant-one", product_id="product-one",
                                 owner_sub="member", run_bound=True)
        with conn.cursor() as cursor:
            cursor.execute("SELECT current_schema()")
            schema = cursor.fetchone()[0]
        with observer.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}"')
        with pytest.raises(HTTPException) as pending:
            read_record(pool, acl, caller, "product-one", "symbol-one")
        assert pending.value.status_code == 404
        conn.autocommit = False
        first = await admission.admit(db, source, candidate)
        with observer.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM understanding_publications WHERE asset_id=%s", (asset_id,))
            assert cursor.fetchone()[0] == 0
        conn.commit()
        admitted = read_record(pool, acl, caller, "product-one", "symbol-one")
        assert admitted["record_id"] == "symbol-one"
        assert admitted["evidence_refs"][0]["version_id"] == "v1"
        edge = read_record(pool, acl, caller, "product-one", "edge-one", kind=None)
        assert edge["kind"] == "edge" and edge["payload"] == {}
        with conn.cursor() as cursor:
            cursor.execute("""INSERT INTO understanding_records
                (publication_id, record_id, kind, record_revision, native_ref, payload, evidence_refs,
                 origin, coverage, actor_id, expected_revision, original_record_id)
                SELECT publication_id, 'owner-annotation', 'annotation', 2, native_ref,
                       '{"correction":{"fact":"owner"}}', evidence_refs, 'documented', coverage,
                       'owner-id', 1, record_id
                FROM understanding_records WHERE publication_id=%s AND record_id='symbol-one'""",
                (first["publication_id"],))
        conn.commit()
        assert (await admission.admit(db, source, candidate)) == first
        conn.commit()
        with observer.cursor() as cursor:
            cursor.execute("SELECT id, state FROM understanding_publications WHERE asset_id=%s", (asset_id,))
            assert cursor.fetchall() == [(first["publication_id"], "current")]
            cursor.execute("SELECT count(*) FROM understanding_records WHERE publication_id=%s", (first["publication_id"],))
            assert cursor.fetchone()[0] == 3
        new_attempt = str(uuid.uuid4())
        with conn.cursor() as cursor:
            cursor.execute("UPDATE knowledge_assets SET ingestion_attempt_id=%s WHERE id=%s", (new_attempt, asset_id))
        with pytest.raises(HTTPException) as failure:
            await admission.admit(db, source, candidate)
        assert failure.value.status_code == 403
        conn.commit()
        with pytest.raises(HTTPException) as stale:
            read_record(pool, acl, caller, "product-one", "symbol-one")
        assert stale.value.status_code == 404
        with observer.cursor() as cursor:
            cursor.execute("SELECT id, state FROM understanding_publications WHERE asset_id=%s", (asset_id,))
            assert cursor.fetchall() == [(first["publication_id"], "current")]
        refreshed_source = SimpleNamespace(**{**vars(source), "attempt_id": new_attempt})
        refreshed = deepcopy(candidate)
        refreshed["source_revision"] = "commit-two"
        refreshed["source_hash"] = "b" * 64
        for record in refreshed["records"]:
            record["native_ref"]["native_revision"] = "commit-two"
        refreshed["records"][0]["payload"] = {"display_name": "refreshed"}
        second = await admission.admit(db, refreshed_source, refreshed)
        conn.commit()
        assert second != first
        acl.get_allowed_product_assets = lambda principal, ids: {asset_id: new_attempt}
        current = read_record(pool, acl, caller, "product-one", "symbol-one")
        assert current["source_revision"] == "commit-two"
        assert current["payload"] == {"display_name": "refreshed"}
        assert (edge["from_id"], edge["to_id"], edge["relation_type"]) == ("entity-a", "entity-b", "calls")
        with pytest.raises(HTTPException) as late:
            await admission.admit(db, source, candidate)
        assert late.value.status_code == 403
        conn.rollback()
        assert read_record(pool, acl, caller, "product-one", "symbol-one")["id"] == second["publication_id"]
        with observer.cursor() as cursor:
            cursor.execute("SELECT id, state FROM understanding_publications WHERE asset_id=%s", (asset_id,))
            assert dict(cursor.fetchall()) == {first["publication_id"]: "superseded", second["publication_id"]: "current"}
    finally:
        conn.rollback()
        conn.autocommit = True
        observer.close()


@pytest.fixture
def admitted_item(understanding_database):
    conn = understanding_database
    asset, attempt, publication = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    with conn.cursor() as cursor:
        cursor.execute("""INSERT INTO knowledge_assets
            (id, tenant_id, product_id, ingestion_attempt_id, refresh_enabled)
            VALUES (%s, 'tenant-one', 'product-one', %s, true)""", (asset, attempt))
        cursor.execute("""INSERT INTO understanding_publications
            (id, tenant_id, product_id, asset_id, attempt_id, binding_generation,
             source_revision, source_hash, producer, producer_version, configuration_revision,
             state, artifact_manifest) VALUES
            (%s, 'tenant-one', 'product-one', %s, %s, 1, 'source-rev-1', %s,
             'fixture', '1', 1, 'current', '[{"version_id":"fixture-version"}]')""",
            (publication, asset, attempt, "a" * 64))
        cursor.execute("""INSERT INTO understanding_records
            (publication_id, record_id, kind, record_revision, native_ref, payload,
             evidence_refs, origin, coverage) VALUES
            (%s, 'fixture-item', 'item', 1, %s::jsonb,
             '{"display_name":"shared-name"}',
             '[{"version_id":"fixture-version","start":0,"end":5}]',
             'extracted', '{}')""",
            (publication, json.dumps({"tenant_id": "tenant-one", "product_id": "product-one",
                                      "source_id": asset, "native_id": "native-item",
                                      "native_revision": "source-rev-1"})))
    yield SimpleNamespace(asset=asset, attempt=attempt, publication=publication, conn=conn)
    with conn.cursor() as cursor:
        cursor.execute("DELETE FROM understanding_records WHERE publication_id=%s", (publication,))
        cursor.execute("DELETE FROM understanding_publications WHERE id=%s", (publication,))
        cursor.execute("DELETE FROM knowledge_assets WHERE id=%s", (asset,))


def scoped_reader(item, principal, *, allow=True):
    from door.understanding import read_record

    pool = SimpleNamespace(getconn=lambda: item.conn, putconn=lambda connection: None)
    acl = SimpleNamespace(get_allowed_product_assets=lambda caller, ids:
                          {item.asset: item.attempt} if allow else {})
    return read_record(pool, acl, principal, "product-one", "fixture-item")


def test_revocation_and_cross_product_reads(admitted_item):
    from fastapi import HTTPException

    from door.acl import CallerPrincipal

    member = CallerPrincipal(github_login="member", tenant_id="tenant-one",
                             product_id="product-one", run_bound=True)
    assert scoped_reader(admitted_item, member)["evidence_refs"][0]["version_id"] == "fixture-version"
    with pytest.raises(HTTPException) as revoked:
        scoped_reader(admitted_item, member, allow=False)
    assert revoked.value.status_code == 404
    for foreign in (
        CallerPrincipal(github_login="member", tenant_id="tenant-two", product_id="product-one", run_bound=True),
        CallerPrincipal(github_login="member", tenant_id="tenant-one", product_id="product-two", run_bound=True),
        CallerPrincipal(github_login="member", tenant_id="tenant-one", product_id="product-one", run_bound=False),
    ):
        with pytest.raises(HTTPException) as denied:
            scoped_reader(admitted_item, foreign)
        assert denied.value.status_code == 404
    with admitted_item.conn.cursor() as cursor:
        cursor.execute("UPDATE knowledge_assets SET status='removed' WHERE id=%s", (admitted_item.asset,))
    with pytest.raises(HTTPException) as removed:
        scoped_reader(admitted_item, member)
    assert removed.value.status_code == 404


def test_disconnection_keeps_retained_import_membership_governed(admitted_item):
    from fastapi import HTTPException

    from door.acl import CallerPrincipal

    member = CallerPrincipal(github_login="member", tenant_id="tenant-one",
                             product_id="product-one", run_bound=True)
    with admitted_item.conn.cursor() as cursor:
        cursor.execute("UPDATE knowledge_assets SET refresh_enabled=false WHERE id=%s", (admitted_item.asset,))
    assert scoped_reader(admitted_item, member)["source_revision"] == "source-rev-1"
    with pytest.raises(HTTPException) as denied:
        scoped_reader(admitted_item, member, allow=False)
    assert denied.value.status_code == 404


@pytest.mark.asyncio
async def test_corrections_survive_refresh(admitted_item):
    from fastapi import HTTPException
    from sqlalchemy.dialects import postgresql
    from src.knowledge import understanding_corrections as corrections

    conn = admitted_item.conn

    class Result:
        def __init__(self, cursor):
            self.rows = [] if not cursor.description else [
                dict(zip([column.name for column in cursor.description], row)) for row in cursor.fetchall()
            ]

        def mappings(self):
            return self

        def all(self):
            return self.rows

    class Database:
        async def execute(self, statement, params):
            compiled = statement.compile(dialect=postgresql.dialect(paramstyle="pyformat"))
            with conn.cursor() as cursor:
                cursor.execute(str(compiled), {key: str(value) if isinstance(value, uuid.UUID) else value
                                               for key, value in {**compiled.params, **params}.items()})
                return Result(cursor)

    db = Database()
    before = await corrections.read(db, "tenant-one", "product-one", "fixture-item")
    assert before["revision"] == 1 and before["corrections"] == []
    first = await corrections.append(db, "tenant-one", "product-one", "fixture-item",
                                     expected_revision=1, value={"fact": "owner says no"}, actor_id="owner-id")
    assert first["revision"] == 2
    assert first["effective"] == {"fact": "owner says no"}
    assert first["corrections"][0]["actor_id"] == "owner-id"
    assert first["corrections"][0]["created_at"] is not None
    assert first["corrections"][0]["evidence_refs"] == before["original"]["evidence_refs"]
    with pytest.raises(HTTPException) as conflict:
        await corrections.append(db, "tenant-one", "product-one", "fixture-item",
                                 expected_revision=1, value={"fact": "stale"}, actor_id="owner-id")
    assert conflict.value.status_code == 409
    with conn.cursor() as cursor:
        cursor.execute("""SELECT record_revision, payload FROM understanding_records
            WHERE publication_id=%s AND record_id='fixture-item'""", (admitted_item.publication,))
        assert cursor.fetchone() == (1, {"display_name": "shared-name"})

    new_attempt, new_publication, other_publication = (str(uuid.uuid4()) for _ in range(3))
    try:
        with conn.cursor() as cursor:
            cursor.execute("""INSERT INTO understanding_publications
                (id, tenant_id, product_id, asset_id, attempt_id, binding_generation,
                 source_revision, source_hash, producer, producer_version, configuration_revision,
                 state, artifact_manifest) VALUES
                (%s, 'tenant-one', 'product-one', %s, %s, 1, 'source-rev-1', %s,
                 'other-contributor', '1', 1, 'current', '[]')""",
                (other_publication, admitted_item.asset, admitted_item.attempt, "a" * 64))
            cursor.execute("""INSERT INTO understanding_records
                (publication_id, record_id, kind, record_revision, native_ref, payload,
                 evidence_refs, origin, coverage)
                SELECT %s, 'other-item', 'item', 1, native_ref, '{"fact":"unrelated"}',
                       evidence_refs, 'extracted', coverage
                FROM understanding_records WHERE publication_id=%s AND record_id='fixture-item'""",
                (other_publication, admitted_item.publication))
        unrelated = await corrections.read(db, "tenant-one", "product-one", "other-item")
        assert unrelated["corrections"] == []
        with conn.cursor() as cursor:
            cursor.execute("UPDATE understanding_publications SET state='superseded' WHERE id=%s",
                           (admitted_item.publication,))
            cursor.execute("UPDATE knowledge_assets SET ingestion_attempt_id=%s WHERE id=%s",
                           (new_attempt, admitted_item.asset))
            cursor.execute("""INSERT INTO understanding_publications
                (id, tenant_id, product_id, asset_id, attempt_id, binding_generation,
                 source_revision, source_hash, producer, producer_version, configuration_revision,
                 state, artifact_manifest) VALUES
                (%s, 'tenant-one', 'product-one', %s, %s, 2, 'source-rev-2', %s,
                 'fixture', '1', 1, 'current', '[{"version_id":"new-version"}]')""",
                (new_publication, admitted_item.asset, new_attempt, "b" * 64))
            cursor.execute("""INSERT INTO understanding_records
                (publication_id, record_id, kind, record_revision, native_ref, payload,
                 evidence_refs, origin, coverage) VALUES
                (%s, 'fixture-item', 'item', 1, %s::jsonb, '{"fact":"inferred yes"}',
                 '[{"version_id":"new-version","start":1,"end":5}]', 'inferred', '{}')""",
                (new_publication, json.dumps({"tenant_id": "tenant-one", "product_id": "product-one",
                                              "source_id": admitted_item.asset, "native_id": "native-item",
                                              "native_revision": "source-rev-2"})))
        refreshed = await corrections.read(db, "tenant-one", "product-one", "fixture-item")
        assert refreshed["original"]["source_revision"] == "source-rev-2"
        assert refreshed["effective"] == {"fact": "owner says no"}
        assert refreshed["conflicting_inference"] is True
        assert refreshed["corrections"][0]["evidence_refs"][0]["version_id"] == "fixture-version"
        assert refreshed["corrections"][0]["source_revision"] == "source-rev-1"
        second = await corrections.append(db, "tenant-one", "product-one", "fixture-item",
                                          expected_revision=2, value={"fact": "still no"}, actor_id="owner-id")
        assert second["revision"] == 3 and len(second["corrections"]) == 2
    finally:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM understanding_records WHERE publication_id=%s", (new_publication,))
            cursor.execute("DELETE FROM understanding_publications WHERE id=%s", (new_publication,))
            cursor.execute("DELETE FROM understanding_records WHERE publication_id=%s", (other_publication,))
            cursor.execute("DELETE FROM understanding_publications WHERE id=%s", (other_publication,))
            cursor.execute("UPDATE understanding_publications SET state='current' WHERE id=%s",
                           (admitted_item.publication,))
            cursor.execute("UPDATE knowledge_assets SET ingestion_attempt_id=%s WHERE id=%s",
                           (admitted_item.attempt, admitted_item.asset))


@pytest.mark.asyncio
async def test_recovery_replays_persisted_product_and_l5_evidence(understanding_database):
    from fastapi import HTTPException
    from adp_platform_common.l5_contributions.contract import canonical, digest, storage_key
    from adp_platform_common.l5_contributions.engine import Consumer, Unavailable
    from door.acl import CallerPrincipal
    from door.understanding import read_l5_record, read_record
    from ..test_product_context_release import release, release_fixture

    connection = understanding_database
    asset, attempt, publication, upload = (str(uuid.uuid4()) for _ in range(4))
    key_arn = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000000"
    with connection.cursor() as cursor:
        cursor.execute("""INSERT INTO knowledge_assets (id, tenant_id, product_id, ingestion_attempt_id)
            VALUES (%s, 'tenant-one', 'product-one', %s)""", (asset, attempt))
        cursor.execute("""INSERT INTO product_context_storage
            (tenant_id, product_id, encryption, kms_key_arn, read_key_arns, updated_by)
            VALUES ('tenant-one', 'product-one', 'managed', %s, %s::jsonb, 'fixture-owner')""",
            (key_arn, json.dumps([key_arn])))
        cursor.execute("""INSERT INTO product_context_uploads
            (id, tenant_id, product_id, bucket, object_key, filename, content_type,
             content_length, sha256, kms_key_arn, requested_by, expires_at, source_version_id, asset_id)
            VALUES (%s, 'tenant-one', 'product-one', 'fixture.invalid', %s, 'owned.md',
             'text/markdown', 8, %s, %s, 'fixture-owner', now() + interval '1 hour', 'version-owned', %s)""",
            (upload, "owned/" + upload, "a" * 64, key_arn, asset))
        cursor.execute("""UPDATE knowledge_assets SET source_upload_id=%s, source_object_version='version-owned'
            WHERE id=%s""", (upload, asset))
        cursor.execute("""INSERT INTO understanding_publications
            (id, tenant_id, product_id, asset_id, attempt_id, binding_generation,
             source_revision, source_hash, producer, producer_version, configuration_revision,
             state, artifact_manifest) VALUES
            (%s, 'tenant-one', 'product-one', %s, %s, 1, 'source-owned', %s,
             'fixture', '1', 1, 'current', '[{"version_id":"version-owned"}]')""",
            (publication, asset, attempt, "a" * 64))
        cursor.execute("""INSERT INTO understanding_records
            (publication_id, record_id, kind, record_revision, native_ref, payload,
             evidence_refs, origin, coverage) VALUES
            (%s, 'owned-item', 'item', 1, %s::jsonb, '{"fact":"retained"}',
             '[{"version_id":"version-owned","start":0,"end":8}]', 'documented', '{}')""",
            (publication, json.dumps({"tenant_id": "tenant-one", "product_id": "product-one",
                                      "source_id": asset, "native_revision": "source-owned"})))

    class PersistedConsumerStore:
        async def read(self, record_key):
            with connection.cursor() as cursor:
                cursor.execute("SELECT document, revision FROM l5_contribution_records WHERE record_key=%s", (record_key,))
                row = cursor.fetchone()
            return (row[0], row[1]) if row else (None, 0)

        async def compare_and_set(self, record_key, revision, document):
            with connection.cursor() as cursor:
                if revision:
                    cursor.execute("""UPDATE l5_contribution_records SET document=%s::jsonb, revision=revision+1
                        WHERE record_key=%s AND revision=%s""", (json.dumps(document), record_key, revision))
                else:
                    cursor.execute("""INSERT INTO l5_contribution_records (record_key, document, revision)
                        VALUES (%s, %s::jsonb, 1) ON CONFLICT DO NOTHING""", (record_key, json.dumps(document)))
                return cursor.rowcount == 1

    async def authorize(_authority):
        return True

    store = PersistedConsumerStore()
    consumer = Consumer(store, authorize)
    scope = {"tenant_id": "tenant-one", "product_id": "product-one", "project_id": "project-one",
             "relationship_revision": "1", "owner_id": "fixture-owner", "visibility": "private"}
    reference = {"tenant_id": "tenant-one", "project_id": "project-one", "record_type": "security_result",
                 "source_connection_id": "source-one", "record_id": "real-l5", "record_revision": "v1"}
    payload = {"schema_version": "1.0", "kind": "security_result", "scope": scope, "result_ref": reference,
               "contribution_id": str(uuid.uuid4()), "run_id": str(uuid.uuid4()),
               "claims": [{"display_name": "independent"}], "evidence": []}
    key = storage_key(scope, reference, "product-context", "1.0")
    authority = {"scope": scope, "result_ref": reference, "destination": "product-context",
                 "contribution_id": payload["contribution_id"], "contribution_hash": digest(payload),
                 "run_id": payload["run_id"], "kind": "security_result", "storage_key": key}
    receipt = await consumer.admit(payload, authority)
    assert await consumer.admit(payload, authority) == receipt
    manifest = [{"record_key": key, "record_revision": "v1", "receipt_id": receipt["receipt_id"],
                 "contribution_hash": digest(payload)}]
    evidence = [{**manifest[0], "start": 0, "end": len(canonical(payload))}]
    with connection.cursor() as cursor:
        cursor.execute("""INSERT INTO understanding_publications
            (id, tenant_id, product_id, l5_record_key, binding_generation, source_revision,
             source_hash, producer, producer_version, configuration_revision, attempt_id, state, artifact_manifest)
            VALUES (%s, 'tenant-one', 'product-one', %s, 1, 'v1', %s, 'security_result', %s,
             1, %s, 'current', %s::jsonb)""", (str(uuid.uuid4()), key, digest(payload),
                                               receipt["consumer_revision"], str(uuid.uuid4()), json.dumps(manifest)))
        cursor.execute("""INSERT INTO understanding_records
            (publication_id, record_id, kind, record_revision, native_ref, payload,
             evidence_refs, origin, coverage)
            SELECT id, 'l5:owned', 'item', 1, %s::jsonb, '{"fact":"retained-l5"}',
                   %s::jsonb, 'documented', '{}' FROM understanding_publications WHERE l5_record_key=%s""",
            (json.dumps({"tenant_id": "tenant-one", "product_id": "product-one", "source_id": key,
                         "native_id": "real-l5", "native_revision": "v1"}), json.dumps(evidence), key))

    revoked_reference = {**reference, "record_revision": "v2"}
    revoked_payload = {**payload, "result_ref": revoked_reference, "contribution_id": str(uuid.uuid4())}
    revoked_key = storage_key(scope, revoked_reference, "product-context", "1.0")
    revoked_authority = {**authority, "result_ref": revoked_reference,
                         "contribution_id": revoked_payload["contribution_id"],
                         "contribution_hash": digest(revoked_payload), "storage_key": revoked_key}
    tombstone = await consumer.invalidate({"invalidation_watermark": 1}, {**revoked_authority, "watermark": 1})
    with pytest.raises(Unavailable):
        await consumer.admit(revoked_payload, revoked_authority)

    principal = CallerPrincipal(github_login="owner", tenant_id="tenant-one",
                                product_id="product-one", owner_sub="fixture-owner", run_bound=True)
    pool = SimpleNamespace(getconn=lambda: connection, putconn=lambda _connection: None)
    acl = SimpleNamespace(get_allowed_product_assets=lambda _caller, _ids: {asset: attempt})
    source = {"record_key": key, "binding_generation": 1, "configuration_revision": 1,
              "contribution_hash": digest(payload)}

    def observe():
        product = read_record(pool, acl, principal, "product-one", "owned-item")
        l5 = read_l5_record(pool, principal, "product-one", key, "l5:owned", source)
        with connection.cursor() as cursor:
            cursor.execute("""SELECT source_upload_id::text, source_object_version FROM knowledge_assets WHERE id=%s""",
                           (asset,))
            source_link = cursor.fetchone()
            cursor.execute("""SELECT source_version_id, sha256, kms_key_arn FROM product_context_uploads WHERE id=%s""",
                           (upload,))
            upload_metadata = cursor.fetchone()
            cursor.execute("""SELECT encryption, kms_key_arn, read_key_arns FROM product_context_storage
                WHERE tenant_id='tenant-one' AND product_id='product-one'""")
            encryption = cursor.fetchone()
            cursor.execute("SELECT document, revision FROM l5_contribution_records WHERE record_key=%s", (revoked_key,))
            revoked = cursor.fetchone()
        assert source_link == (upload, "version-owned")
        assert upload_metadata == ("version-owned", "a" * 64, key_arn)
        assert encryption == ("managed", key_arn, [key_arn])
        assert revoked[0]["watermark"] == tombstone["applied_watermark"] == 1
        assert revoked[0]["invalidation_receipt"] == tombstone
        return {name: "sha256:" + hashlib.sha256(canonical(value)).hexdigest() for name, value in {
            "native_sources": [source_link, upload_metadata, l5["native_ref"]],
            "prior_evidence": [product["evidence_refs"], l5["evidence_refs"], l5["payload"]],
            "tombstones": revoked,
            "encryption_state": encryption,
        }.items()}

    before = observe()
    connection.autocommit = False
    try:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM understanding_records WHERE publication_id=%s", (publication,))
            cursor.execute("UPDATE l5_contribution_records SET document=jsonb_set(document, '{watermark}', '1') WHERE record_key=%s", (key,))
            cursor.execute("UPDATE product_context_storage SET encryption='shared' WHERE product_id='product-one'")
            cursor.execute("SELECT count(*) FROM understanding_records WHERE publication_id=%s", (publication,))
            assert cursor.fetchone()[0] == 0
        with pytest.raises(HTTPException) as interrupted:
            read_record(pool, acl, principal, "product-one", "owned-item")
        assert interrupted.value.status_code == 404
    finally:
        connection.rollback()
        connection.autocommit = True

    after = observe()
    active, _ = release_fixture()
    recovery = deepcopy(active)
    recovery["build_revision"] = "c" * 40
    assert release.rehearse_recovery(active, recovery, before, after, 1)["retained_state"] == before
    assert await consumer.admit(payload, authority) == receipt
    assert (await store.read(revoked_key))[0]["watermark"] == 1
    with pytest.raises(Unavailable):
        await consumer.read(revoked_authority, projection=True)
    with pytest.raises(Unavailable):
        await consumer.admit(revoked_payload, revoked_authority)
    with pytest.raises(ValueError, match="second and final"):
        release.rehearse_recovery(active, recovery, before, after, 2)
