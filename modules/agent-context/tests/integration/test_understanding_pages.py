"""Real PostgreSQL: pages stay invisible until complete and cannot cross attempts."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import create_engine, text

from .test_product_understanding_store import understanding_database  # noqa: F401


@pytest.fixture
def paged_db(understanding_database, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "paged-publication-isolated-test-key-32-bytes")
    conn = understanding_database
    with conn.cursor() as cursor:
        cursor.execute("ALTER TABLE knowledge_assets ADD COLUMN IF NOT EXISTS product_source jsonb")
        cursor.execute("ALTER TABLE knowledge_assets ADD COLUMN IF NOT EXISTS metadata jsonb")
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
        cursor.execute("SELECT to_regclass('understanding_publication_pages')")
        installed = cursor.fetchone()[0]
    if not installed:

        class Operations:
            def execute(self, statement):
                with conn.cursor() as cursor:
                    cursor.execute(statement)

        path = Path(__file__).resolve().parents[2] / "alembic/versions/021_understanding_pages.py"
        spec = importlib.util.spec_from_file_location("pages_migration", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        monkeypatch.setattr(module, "op", Operations())
        module.upgrade()
    engine = create_engine(
        "postgresql+psycopg2://",
        creator=lambda: __import__("psycopg2").connect(conn.dsn),
        connect_args={"options": "-csearch_path=" + schema},
    )
    connection = engine.connect()
    connection.execute(text('SET search_path TO "' + schema + '"'))
    connection.commit()

    class Database:
        async def execute(self, statement, params=None):
            return connection.execute(statement, params or {})

        async def scalar(self, statement, params=None):
            return connection.scalar(statement, params or {})

        def begin_nested(self):
            class Nested:
                async def __aenter__(self):
                    self.transaction = connection.begin_nested()

                async def __aexit__(self, kind, error, trace):
                    self.transaction.rollback() if error else self.transaction.commit()

            return Nested()

    try:
        yield Database(), connection
    finally:
        connection.rollback()
        connection.close()
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize(
    "fault,count",
    [
        (None, 1),
        (None, 250),
        (None, 2048),
        ("duplicate", 1),
        ("foreign", 1),
        ("span", 1),
        ("dangling", 1),
    ],
)
async def test_atomic_paged_publication(paged_db, monkeypatch, fault, count, replacement):
    from adp_platform_common.understanding_paging import content_digest
    from fastapi import HTTPException
    from src.knowledge import understanding_pages as pages

    db, connection = paged_db
    asset, attempt = str(uuid.uuid4()), str(uuid.uuid4())
    connection.execute(
        text("""INSERT INTO knowledge_assets
        (id, tenant_id, product_id, status, ingestion_attempt_id)
        VALUES (CAST(:asset AS uuid), 'tenant', 'product', 'indexing', CAST(:attempt AS uuid))"""),
        {"asset": asset, "attempt": attempt},
    )
    authority = SimpleNamespace(
        asset_id=asset,
        attempt_id=attempt,
        tenant_id="tenant",
        product_id="product",
        product_source={"binding_generation": 1},
        permits_object=lambda key: key.startswith("admitted/"),
    )

    async def storage(*args):
        return SimpleNamespace(bucket="bucket")

    monkeypatch.setattr(pages.product_storage, "load_storage", storage)
    monkeypatch.setattr(
        pages, "verified_objects", lambda *args: {("bucket", "admitted/source", "v1"): 10}
    )
    artifact = {
        "bucket": "bucket",
        "object_key": "admitted/source",
        "version_id": "v1",
        "sha256": "c" * 64,
    }
    header = {
        "source_revision": "r1",
        "source_hash": "a" * 64,
        "binding_generation": 1,
        "producer": "structure",
        "producer_version": "scip-v1",
        "configuration_revision": 1,
    }

    def record(record_id):
        return {
            "record_id": record_id,
            "record_revision": 1,
            "kind": "entity",
            "native_ref": {
                "tenant_id": "tenant",
                "product_id": "product",
                "source_id": asset,
                "native_id": record_id,
                "native_revision": "r1",
            },
            "payload": {"type": "file", "file": record_id},
            "coverage": {},
            "origin": "extracted",
            "evidence_refs": [{**artifact, "start": 0, "end": 1}],
        }

    records = [[record("a.py"), *[record(f"a{n}.py") for n in range(1, count)]], [record("b.py")]]
    if fault == "duplicate":
        records[1] = records[0]
    elif fault == "foreign":
        records[1][0]["native_ref"]["product_id"] = "foreign"
    elif fault == "span":
        records[1][0]["evidence_refs"][0]["end"] = 11
    elif fault == "dangling":
        records[1][0].update(kind="edge", from_id="a.py", to_id="missing.py", relation_type="calls")
    if count >= 250:
        for name in ("caller", "callee"):
            symbol = record(name)
            symbol["payload"] = {"type": "symbol", "kind": "function", "name": name, "file": "b.py"}
            records[1].append(symbol)
        edge = record("call-edge")
        edge.update(kind="edge", from_id="caller", to_id="callee", relation_type="calls")
        edge["payload"] = {"type": "call", "file": "b.py", "line": 1}
        records[1].append(edge)
    manifest = [
        {
            "sha256": content_digest(rows),
            "record_count": len(rows),
            "byte_count": len(
                json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
            ),
        }
        for rows in records
    ]
    previous = str(uuid.uuid4())
    if replacement:
        connection.execute(
            text("""INSERT INTO understanding_publications
            (id, tenant_id, product_id, asset_id, attempt_id, binding_generation,
             source_revision, source_hash, producer, producer_version,
             configuration_revision, state, artifact_manifest)
            VALUES (CAST(:id AS uuid), 'tenant', 'product', CAST(:asset AS uuid),
                    CAST(:attempt AS uuid), 1, 'r0', :hash, 'structure', 'scip-v1',
                    1, 'current', CAST(:artifacts AS jsonb))"""),
            {
                "id": previous,
                "asset": asset,
                "attempt": str(uuid.uuid4()),
                "hash": "b" * 64,
                "artifacts": json.dumps([artifact]),
            },
        )

    def previous_state():
        return connection.scalar(
            text("SELECT state FROM understanding_publications WHERE id=CAST(:id AS uuid)"),
            {"id": previous},
        )

    begin = {**header, "artifacts": [artifact], "pages": manifest}
    started = await pages.command(db, authority, "begin", begin)
    assert await pages.command(db, authority, "begin", begin) == started
    selected = {**header, "publication_id": started["publication_id"]}

    def visible():
        return connection.scalar(
            text(
                "SELECT count(*) FROM understanding_publications WHERE asset_id=CAST(:id AS uuid) AND state='current'"
            ),
            {"id": asset},
        )

    assert visible() == int(replacement)
    assert previous_state() == ("current" if replacement else None)
    first = {**selected, "page_index": 0, "records": records[0]}
    assert await pages.command(db, authority, "page", first) == await pages.command(
        db, authority, "page", first
    )
    assert visible() == int(replacement)
    assert previous_state() == ("current" if replacement else None)
    with pytest.raises(HTTPException, match="missing"):
        await pages.command(db, authority, "commit", selected)
    assert visible() == int(replacement)
    assert previous_state() == ("current" if replacement else None)
    with pytest.raises(HTTPException, match="differs"):
        await pages.command(
            db,
            authority,
            "page",
            {**first, "records": [{**records[0][0], "payload": {"changed": True}}]},
        )
    foreign = SimpleNamespace(**{**vars(authority), "attempt_id": str(uuid.uuid4())})
    with pytest.raises(HTTPException):
        await pages.command(
            db, foreign, "page", {**selected, "page_index": 1, "records": records[1]}
        )
    second = {**selected, "page_index": 1, "records": records[1]}
    if fault in {"duplicate", "foreign", "span"}:
        with pytest.raises(HTTPException):
            await pages.command(db, authority, "page", second)
        assert visible() == int(replacement)
        assert previous_state() == ("current" if replacement else None)
        return
    await pages.command(db, authority, "page", second)
    if fault == "dangling":
        with pytest.raises(HTTPException, match="endpoint"):
            await pages.command(db, authority, "commit", selected)
        assert visible() == int(replacement)
        assert previous_state() == ("current" if replacement else None)
        return
    result = await pages.command(db, authority, "commit", selected)
    assert result["state"] == "admitted" and visible() == 1
    assert previous_state() == ("superseded" if replacement else None)
    assert await pages.command(db, authority, "commit", selected) == result
    assert await pages.command(db, authority, "page", first)
    assert connection.scalar(
        text("SELECT count(*) FROM understanding_records WHERE publication_id=CAST(:id AS uuid)"),
        {"id": started["publication_id"]},
    ) == count + len(records[1])
    if count >= 250:
        from door.product_neighborhood import neighborhood

        with connection.connection.cursor() as cursor:
            selected_rows, truncated = neighborhood(
                cursor, {"id": started["publication_id"]}, "b.py"
            )
            assert {row["record_id"] for row in selected_rows} == {
                "b.py",
                "caller",
                "callee",
                "call-edge",
            }
            assert truncated is False
            missing, truncated = neighborhood(
                cursor, {"id": started["publication_id"]}, "missing.py"
            )
            assert missing == [] and truncated is False
            selected_rows, truncated = neighborhood(
                cursor, {"id": started["publication_id"]}, "caller"
            )
            assert {row["record_id"] for row in selected_rows} == {"caller", "callee", "call-edge"}
            assert truncated is False
            selected_rows, truncated = neighborhood(
                cursor, {"id": started["publication_id"]}, "caller", max_nodes=1
            )
            assert {row["record_id"] for row in selected_rows} == {"caller"} and truncated is True
        from src.knowledge.product_trace import STRUCTURE_ROWS
        from src.knowledge.product_trace_window import bounded_trace_rows

        connection.execute(
            text("""UPDATE knowledge_assets SET status='complete',
            product_source=CAST(:source AS jsonb), metadata=CAST(:metadata AS jsonb)
            WHERE id=CAST(:asset AS uuid)"""),
            {
                "asset": asset,
                "source": json.dumps({"binding_generation": 1}),
                "metadata": json.dumps(
                    {
                        "context_plan": {
                            "binding_generation": 1,
                            "configuration_revision": 1,
                            "source_revision": "r1",
                        }
                    }
                ),
            },
        )
        from src.knowledge.product_map import map_record_window

        map_scope = {"tenant": "tenant", "product": "product", "asset": asset}
        mapped, map_truncated = await map_record_window(db, map_scope, 200)
        assert {row["record_id"] for row in mapped} == {"caller", "callee", "call-edge"}
        assert map_truncated is True
        one, map_truncated = await map_record_window(db, map_scope, 1)
        assert len(one) == 1 and one[0]["kind"] == "entity" and map_truncated
        foreign_rows, _ = await map_record_window(db, {**map_scope, "product": "foreign"}, 200)
        assert foreign_rows == []
        scope = {"tenant": "tenant", "product": "product", "assets": [asset]}
        rows, truncated = await bounded_trace_rows(
            db, STRUCTURE_ROWS, scope, "caller", max_nodes=200, max_depth=3
        )
        assert {row["record_id"] for row in rows} == {
            "caller",
            "callee",
            "call-edge",
        } and not truncated
        rows, truncated = await bounded_trace_rows(
            db, STRUCTURE_ROWS, scope, "caller", max_nodes=200, max_depth=0
        )
        assert {row["record_id"] for row in rows} == {"caller"} and truncated
        rows, truncated = await bounded_trace_rows(
            db,
            STRUCTURE_ROWS,
            {**scope, "product": "foreign"},
            "caller",
            max_nodes=200,
            max_depth=3,
        )
        assert rows == []
    connection.commit()
