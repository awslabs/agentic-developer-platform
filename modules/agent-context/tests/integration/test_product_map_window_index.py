"""The actual Product map query preserves results and avoids a full graph sort."""

import importlib.util
import json
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from .test_understanding_pages import paged_db  # noqa: F401
from .test_product_understanding_store import understanding_database  # noqa: F401


@pytest.mark.asyncio
async def test_large_map_uses_ordered_index_without_changing_results(paged_db, monkeypatch):  # noqa: F811
    from src.knowledge.product_map import map_record_window

    db, connection = paged_db
    asset, attempt, publication = (str(uuid.uuid4()) for _ in range(3))
    connection.execute(text("""INSERT INTO knowledge_assets
        (id,tenant_id,product_id,status,ingestion_attempt_id,product_source,metadata)
        VALUES (CAST(:asset AS uuid),'map-tenant','map-product','complete',CAST(:attempt AS uuid),
        CAST(:source AS jsonb), CAST(:metadata AS jsonb))"""),
        {"asset": asset, "attempt": attempt, "source": json.dumps({"binding_generation": 1}),
         "metadata": json.dumps({"context_plan": {"source_revision": "r1", "configuration_revision": 1}})})
    connection.execute(text("""INSERT INTO understanding_publications
        (id,tenant_id,product_id,asset_id,attempt_id,binding_generation,source_revision,source_hash,
         producer,producer_version,configuration_revision,state,artifact_manifest)
        VALUES (CAST(:publication AS uuid),'map-tenant','map-product',CAST(:asset AS uuid),
        CAST(:attempt AS uuid),1,'r1',:hash,'structure','scip-v1',1,'current','[]')"""),
        {"publication": publication, "asset": asset, "attempt": attempt, "hash": "a" * 64})
    connection.execute(text("""INSERT INTO understanding_records
        (publication_id,record_id,kind,record_revision,native_ref,payload,evidence_refs,
         origin,coverage,from_id,to_id,relation_type)
        SELECT CAST(:publication AS uuid),i::text,
          CASE WHEN i>10000 THEN 'edge' ELSE 'entity' END,1,'{}',
          jsonb_build_object('type',CASE WHEN i>10000 THEN 'call' ELSE 'file' END,
                             'file',(i%700)::text||'.py','body',repeat('evidence',100)),
          '[]','extracted','{}',
          CASE WHEN i>10000 THEN '1' END,CASE WHEN i>10000 THEN '2' END,
          CASE WHEN i>10000 THEN 'calls' END
        FROM generate_series(1,30000) AS i"""), {"publication": publication})
    connection.commit()
    connection.execute(text("ANALYZE understanding_records"))
    connection.commit()
    scope = {"tenant": "map-tenant", "product": "map-product", "asset": asset}
    before, truncated = await map_record_window(db, scope, 200)
    assert truncated and len(before) == 102
    connection.commit()
    migration_path = Path(__file__).resolve().parents[2] / "alembic/versions/022_product_map_window.py"
    spec = importlib.util.spec_from_file_location("map_window_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    raw = connection.connection.driver_connection
    raw.autocommit = True

    class Operations:
        def get_context(self):
            return SimpleNamespace(autocommit_block=nullcontext)

        def execute(self, sql):
            with raw.cursor() as cursor:
                cursor.execute(sql)

    monkeypatch.setattr(migration, "op", Operations())
    migration.upgrade()
    raw.autocommit = False
    plans = []

    class Explained:
        async def execute(self, statement, params=None):
            plans.append(connection.execute(text("EXPLAIN (FORMAT JSON) " + str(statement)), params).scalar())
            return await db.execute(statement, params)

    after, after_truncated = await map_record_window(Explained(), scope, 200)
    assert after_truncated == truncated and after == before
    encoded = json.dumps(plans[1])
    assert '"Index Name": "ix_understanding_map_window"' in encoded
    assert '"Node Type": "Sort"' not in encoded
    assert '"Node Type": "Seq Scan"' not in encoded
    foreign, _ = await map_record_window(db, {**scope, "product": "foreign"}, 200)
    assert foreign == []
