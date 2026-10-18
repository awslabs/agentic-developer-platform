"""SCN-8176-04: V2 indexes existing refusals without changing V1 or the ledger."""

import json

import psycopg2
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.orchestration.decision_projection import projection_sql
from src.orchestration.models import OrchestrationDecision
from tests.migrations.conftest_postgres import downgrade, to_async_url, upgrade
from tests.orchestration import test_list_flows as fixtures
from tests.orchestration.decision_projection_fixture import apply_migration


async def test_existing_refusal_index_upgrade_recovery_and_safe_downgrade(pg_url):
    upgrade(pg_url, "105_flow_cost_covering")
    engine = create_async_engine(to_async_url(pg_url))
    connection = psycopg2.connect(pg_url)
    connection.autocommit = True
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            flow = await fixtures.seed_flow(session, slug="repository-refusal-migration")
            node = await fixtures.seed_node(session, flow, node_ref="eval", kind="eval")
            for number in range(2):
                session.add(
                    OrchestrationDecision(
                        id=f"{number:036d}",
                        org_id=flow.org_id,
                        flow_id=flow.id,
                        node_id=node.id,
                        actor_id="system:repository-evaluation",
                        actor_kind="service",
                        actor_role="engine",
                        kind="transition_rejected",
                        rejection_reason='{"action":"repository_evaluation_blocked"}',
                    )
                )
            await session.commit()
        with connection.cursor() as cursor:
            cursor.execute("SELECT id, rejection_reason FROM orchestration_decisions ORDER BY id")
            before = cursor.fetchall()
            cursor.execute("SELECT adp_decision_category_v1(kind, actor_id, actor_kind, reason, rejection_reason) FROM orchestration_decisions")
            assert cursor.fetchall() == [(None,), (None,)]
            # Simulate a previous interrupted/failed concurrent index build.
            with pytest.raises(psycopg2.errors.UniqueViolation):
                cursor.execute("CREATE UNIQUE INDEX CONCURRENTLY ix_decision_display_category_v2 ON orchestration_decisions (kind)")
            cursor.execute("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass('ix_decision_display_category_v2')")
            assert cursor.fetchone() == (False,)
        upgrade(pg_url, "107_repository_eval_display")
        # The migration can safely resume after a successful concurrent build.
        async with engine.connect() as database:
            await database.run_sync(apply_migration)
        with connection.cursor() as cursor:
            cursor.execute("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass('ix_decision_display_category_v2')")
            assert cursor.fetchone() == (True,)
            cursor.execute(
                "SELECT adp_decision_category_v1(kind, actor_id, actor_kind, reason, rejection_reason), "
                "adp_decision_category_v2(kind, actor_id, actor_kind, reason, rejection_reason) FROM orchestration_decisions"
            )
            assert cursor.fetchall() == [(None, 9), (None, 9)]
            query = projection_sql().replace(":org_id", "%(org_id)s").replace(":flow_id", "%(flow_id)s").replace(":node_ids", "%(node_ids)s")
            cursor.execute(query, {"org_id": flow.org_id, "flow_id": flow.id, "node_ids": json.dumps([node.id])})
            assert len(cursor.fetchall()) == 1
        downgrade(pg_url, "105_flow_cost_covering")
        with connection.cursor() as cursor:
            cursor.execute("SELECT id, rejection_reason FROM orchestration_decisions ORDER BY id")
            assert cursor.fetchall() == before
            cursor.execute("SELECT to_regclass('ix_decision_display_category'), to_regclass('ix_decision_display_category_v2')")
            assert cursor.fetchone() == ("ix_decision_display_category", None)
            cursor.execute("SELECT to_regprocedure('adp_decision_category_v2(text,text,text,text,text)')")
            assert cursor.fetchone() == (None,)
    finally:
        connection.close()
        await engine.dispose()
