"""Real PostgreSQL coverage for selected guide/repository source-ID collisions."""

from types import SimpleNamespace

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.knowledge.product_prepare_routes import _selection_needs_discovery
from tests.migrations import conftest_postgres as postgres

pg_server = postgres.pg_server
pg_url = postgres.pg_url


async def test_discovery_collision_is_scoped_and_includes_binding_ids(pg_url):
    engine = create_async_engine(postgres.to_async_url(pg_url))
    actor = SimpleNamespace(org_id="tenant")
    try:
        async with engine.connect() as db:
            await db.execute(
                text("""CREATE TEMP TABLE knowledge_assets (
                id uuid PRIMARY KEY, tenant_id text, product_id text,
                asset_type text, product_source jsonb)""")
            )
            await db.execute(
                text("""CREATE TEMP TABLE understanding_publications (
                asset_id uuid, tenant_id text, product_id text, state text, producer text)""")
            )
            for number, tenant, product, kind in (
                (1, "tenant", "product", "repo"),
                (2, "tenant", "product", "doc"),
                (3, "tenant", "product", "url"),
                (4, "foreign", "product", "repo"),
                (5, "tenant", "foreign", "repo"),
                (6, "tenant", "product", "doc"),
            ):
                await db.execute(
                    text("""INSERT INTO knowledge_assets VALUES
                        (CAST(:id AS uuid), :tenant, :product, :kind, jsonb_build_object('binding_id', CAST(:binding AS text)))"""),
                    {
                        "id": f"00000000-0000-0000-0000-{number:012}",
                        "tenant": tenant,
                        "product": product,
                        "kind": kind,
                        "binding": f"binding-{number}",
                    },
                )
            for number, state, producer in ((2, "current", "documentation"), (3, "current", "search"), (6, "retired", "search")):
                await db.execute(
                    text("""INSERT INTO understanding_publications VALUES
                        (CAST(:id AS uuid), 'tenant', 'product', :state, :producer)"""),
                    {"id": f"00000000-0000-0000-0000-{number:012}", "state": state, "producer": producer},
                )
            for number, expected in ((1, True), (2, False), (3, True), (4, False), (5, False), (6, False)):
                for source in (f"binding-{number}", f"00000000-0000-0000-0000-{number:012}"):
                    assert await _selection_needs_discovery(db, actor, "product", [source]) is expected
            assert not await _selection_needs_discovery(db, actor, "product", ["retained-service"])
            assert await _selection_needs_discovery(db, actor, "product", ["binding-2", "binding-3"])
    finally:
        await engine.dispose()
