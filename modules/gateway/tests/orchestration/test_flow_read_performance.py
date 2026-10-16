"""Request-wide lineage query and response regressions for flow reads."""

# ruff: noqa: F811 -- imported pytest fixtures are requested by the tests

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, insert, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.orchestration.amend import amend_plan
from src.orchestration.compile import compile_proposal
from src.orchestration.models import OrchestrationAcceptedPlan, OrchestrationDecision, OrchestrationNode
from src.orchestration.repository import OrchestrationRepository
from src.shared.models.base import Base
from tests.orchestration import test_pending_amendments as fixtures
from tests.orchestration.test_list_flows import app_with_router, seed_flow, seed_node, session  # noqa: F401
from tests.orchestration.test_list_flows import client_for as sync_client_for
from tests.orchestration.test_progress_projection import execution


@asynccontextmanager
async def client_for(app):
    """Keep asyncpg database work on the fixture's event loop."""
    # Reuse the established auth overrides without starting TestClient's portal.
    sync_client_for(app).close()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        yield client


def request_statement_recorder(session):
    statements = []

    def record(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(session.bind.sync_engine, "before_cursor_execute", record)

    def stop():
        event.remove(session.bind.sync_engine, "before_cursor_execute", record)

    return statements, stop


def lineage_statements(statements):
    return [
        sql
        for sql in statements
        if (
            "FROM orchestration_executions JOIN orchestration_accepted_plans" in sql
            or "FROM orchestration_accepted_plans LEFT OUTER JOIN orchestration_decisions" in sql
            or "FROM orchestration_flows" in sql
            and "orchestration_flows.slug" in sql
            and "orchestration_flows.id IN" in sql
        )
    ]


async def test_bounded_lineage_queries_cover_rows_chips_waves_and_graph(session, app_with_router):
    proposal = fixtures.base_proposal()
    compiled = await compile_proposal(session, proposal, fixtures.approval())
    story = await session.scalar(
        select(OrchestrationNode).where(OrchestrationNode.flow_id == compiled.flow_id, OrchestrationNode.node_ref == "story-a")
    )
    story.state, story.attempts = "running", 1
    await session.commit()
    await execution(session, story, accepted_plan_version=1, status="blocked", block_code="human_input_required")
    await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()

    for flow_index in range(19):
        flow = await seed_flow(session, slug=f"owned-flow-{flow_index:02d}")
        for node_index in range(100):
            await seed_node(session, flow, node_ref=f"node-{node_index:03d}")
    await session.commit()

    statements, stop = request_statement_recorder(session)
    try:
        async with client_for(app_with_router) as client:
            listing = await client.get("/orchestration/flows")
            list_lineage = lineage_statements(statements)
            graph = await client.get(f"/orchestration/flows/{compiled.flow_id}")
    finally:
        stop()
    assert listing.status_code == 200, listing.text
    assert graph.status_code == 200, graph.text
    body = listing.json()
    assert body["total"] == 20
    amended = next(flow for flow in body["flows"] if flow["id"] == compiled.flow_id)
    assert amended["display_counts"]["stalled"] == 1
    assert amended["waves"] and any(wave["display_counts"]["stalled"] == 1 for wave in amended["waves"])
    assert body["status_counts"]["attention_needed"] == 1
    assert sum(body["status_counts"].values()) == 20
    graph_story = next(node for node in graph.json()["nodes"] if node["id"] == story.id)
    assert graph_story["display_state"] == "stalled"
    graph_lineage = lineage_statements(statements)[len(list_lineage) :]
    assert 0 < len(list_lineage) <= 8, list_lineage
    assert 0 < len(graph_lineage) <= 8, graph_lineage


@pytest.mark.parametrize("corruption", ["missing_receipt", "foreign_receipt", "missing_predecessor"])
async def test_lineage_refusals_do_not_grant_stalled_state(session, app_with_router, corruption):
    compiled = await compile_proposal(session, fixtures.base_proposal(), fixtures.approval())
    story = await session.scalar(
        select(OrchestrationNode).where(OrchestrationNode.flow_id == compiled.flow_id, OrchestrationNode.node_ref == "story-a")
    )
    evaluation = await session.scalar(
        select(OrchestrationNode).where(OrchestrationNode.flow_id == compiled.flow_id, OrchestrationNode.node_ref == "eval")
    )
    story.state, story.attempts = "running", 1
    await session.commit()
    await execution(session, story, accepted_plan_version=1, status="blocked", block_code="human_input_required")
    await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()
    evaluation.state, evaluation.attempts = "running", 1
    await execution(session, evaluation, accepted_plan_version=1, status="blocked", block_code="human_input_required")
    await session.commit()

    story_id, evaluation_id = story.id, evaluation.id
    async with client_for(app_with_router) as client:
        valid = await client.get(f"/orchestration/flows/{compiled.flow_id}")
        assert valid.status_code == 200, valid.text
        states = {node["id"]: node["display_state"] for node in valid.json()["nodes"]}
        assert states[story_id] == "stalled"
        assert states[evaluation_id] != "stalled"

        plans = (await session.scalars(select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.flow_id == compiled.flow_id))).all()
        current = next(plan for plan in plans if plan.superseded_at is None)
        if corruption == "missing_predecessor":
            await session.delete(next(plan for plan in plans if plan.version == 1))
        elif corruption == "missing_receipt":
            current.accepted_by_decision_id = "missing-decision"
        else:
            receipt = OrchestrationDecision(
                org_id="foreign-tenant",
                flow_id=compiled.flow_id,
                kind="plan_amended",
                actor_id="someone",
                actor_role="org_admin",
                actor_kind="human",
                reason="foreign receipt",
            )
            session.add(receipt)
            await session.flush()
            current.accepted_by_decision_id = receipt.id
        await session.commit()
        session.expire_all()
        refused = await client.get(f"/orchestration/flows/{compiled.flow_id}")
        assert refused.status_code == 200, refused.text
        states = {node["id"]: node["display_state"] for node in refused.json()["nodes"]}
        assert states[story_id] != "stalled"
        assert states[evaluation_id] != "stalled"
        listing = await client.get("/orchestration/flows")
        assert listing.status_code == 200, listing.text
        assert listing.json()["flows"][0]["display_counts"]["stalled"] == 0
        assert (await client.get(f"/orchestration/flows/{'foreign-flow-id'}")).status_code == 404


async def test_lineage_refuses_101_hops_but_not_99_or_100(session, app_with_router):
    compiled = await compile_proposal(session, fixtures.base_proposal(), fixtures.approval())
    story = await session.scalar(
        select(OrchestrationNode).where(OrchestrationNode.flow_id == compiled.flow_id, OrchestrationNode.node_ref == "story-a")
    )
    story.state, story.attempts = "running", 1
    await session.commit()
    await execution(session, story, accepted_plan_version=1, status="blocked", block_code="human_input_required")
    await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()
    current = await session.scalar(
        select(OrchestrationAcceptedPlan).where(
            OrchestrationAcceptedPlan.flow_id == compiled.flow_id, OrchestrationAcceptedPlan.superseded_at.is_(None)
        )
    )

    async with client_for(app_with_router) as client:
        for version in range(3, 103):
            current.superseded_at = datetime.now(UTC)
            decision = OrchestrationDecision(
                org_id=fixtures.ORG_A,
                flow_id=compiled.flow_id,
                kind="plan_amended",
                actor_id="owner",
                actor_role="org_admin",
                actor_kind="human",
                reason="same definition",
            )
            session.add(decision)
            await session.flush()
            next_plan = OrchestrationAcceptedPlan(
                org_id=fixtures.ORG_A,
                flow_id=compiled.flow_id,
                version=version,
                plan_document=current.plan_document,
                plan_hash=current.plan_hash,
                accepted_by_decision_id=decision.id,
            )
            session.add(next_plan)
            await session.commit()
            current = next_plan
            if version in (100, 101, 102):
                response = await client.get(f"/orchestration/flows/{compiled.flow_id}")
                assert response.status_code == 200, response.text
                actual = next(node for node in response.json()["nodes"] if node["id"] == story.id)
                assert (actual["display_state"] == "stalled") is (version <= 101)


async def test_candidate_overflow_does_not_poison_smaller_page_waves(session, app_with_router):
    compiled = await compile_proposal(session, fixtures.base_proposal(), fixtures.approval())
    story = await session.scalar(
        select(OrchestrationNode).where(OrchestrationNode.flow_id == compiled.flow_id, OrchestrationNode.node_ref == "story-a")
    )
    story.state, story.attempts = "running", 1
    await session.commit()
    await execution(session, story, accepted_plan_version=1, status="blocked", block_code="human_input_required")
    await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()

    overflow_flow = await seed_flow(session, slug="candidate-overflow")
    session.add_all(
        [
            OrchestrationAcceptedPlan(
                org_id=fixtures.ORG_A,
                flow_id=overflow_flow.id,
                version=version,
                plan_document={},
                plan_hash="invalid",
                superseded_at=datetime.now(UTC) if version == 1 else None,
            )
            for version in (1, 2)
        ]
    )
    await session.commit()

    async with client_for(app_with_router) as client:
        for node_index in range(1000):
            node = await seed_node(session, overflow_flow, node_ref=f"overflow-{node_index}", state="running")
            node.attempts = 1
            await execution(session, node, accepted_plan_version=1, status="blocked", block_code="human_input_required")
            if node_index in (998, 999):
                await session.commit()
                response = await client.get("/orchestration/flows?limit=1")
                assert response.status_code == 200, response.text
                body = response.json()
                primary = next(flow for flow in body["flows"] if flow["id"] == compiled.flow_id)
                if node_index == 998:  # Exactly 1,000 candidates, including the preserved story.
                    assert primary["display_counts"]["stalled"] == 1
                    assert body["status_counts"]["attention_needed"] == 1
                else:  # The 1,001st candidate refuses the tenant-wide scope only.
                    assert primary["display_counts"]["stalled"] == 0
                    assert body["status_counts"]["attention_needed"] == 0
                    assert any(wave["display_counts"]["stalled"] == 1 for wave in primary["waves"])
                    detail = await client.get(f"/orchestration/flows/{compiled.flow_id}")
                    assert detail.status_code == 200, detail.text
                    assert next(item for item in detail.json()["nodes"] if item["id"] == story.id)["display_state"] == "stalled"


async def test_plan_receipt_overflow_refuses_tenant_but_keeps_complete_page(session, app_with_router):
    compiled = await compile_proposal(session, fixtures.base_proposal(), fixtures.approval())
    story = await session.scalar(
        select(OrchestrationNode).where(OrchestrationNode.flow_id == compiled.flow_id, OrchestrationNode.node_ref == "story-a")
    )
    story.state, story.attempts = "running", 1
    await session.commit()
    await execution(session, story, accepted_plan_version=1, status="blocked", block_code="human_input_required")
    await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()

    overflow_flow = await seed_flow(session, slug="plan-overflow")
    overflow_node = await seed_node(session, overflow_flow, node_ref="unverified", state="running")
    overflow_node.attempts = 1
    await execution(session, overflow_node, accepted_plan_version=1, status="blocked", block_code="human_input_required")
    await session.execute(
        insert(OrchestrationAcceptedPlan),
        [
            {
                "org_id": fixtures.ORG_A,
                "flow_id": overflow_flow.id,
                "version": version,
                "plan_document": {},
                "plan_hash": "invalid",
                "superseded_at": datetime.now(UTC) if version < 10000 else None,
            }
            for version in range(1, 10001)
        ],
    )
    await session.commit()

    async with client_for(app_with_router) as client:
        response = await client.get("/orchestration/flows?limit=1")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 2
        primary = body["flows"][0]
        assert primary["id"] == compiled.flow_id
        assert primary["display_counts"]["stalled"] == 0
        assert body["status_counts"]["attention_needed"] == 0
        assert any(wave["display_counts"]["stalled"] == 1 for wave in primary["waves"])
        detail = await client.get(f"/orchestration/flows/{compiled.flow_id}")
        assert detail.status_code == 200, detail.text
        assert next(item for item in detail.json()["nodes"] if item["id"] == story.id)["display_state"] == "stalled"


async def test_postgres_snapshot_sets_read_only_isolation_before_projection(monkeypatch):
    from src.orchestration import routes

    events = []
    read_db = object()

    @asynccontextmanager
    async def transaction():
        events.append("begin")
        yield
        events.append("end transaction")

    @asynccontextmanager
    async def connection():
        events.append("connect")
        yield SimpleNamespace(
            begin=transaction,
            dialect=SimpleNamespace(name="postgresql"),
            execute=AsyncMock(side_effect=lambda sql: events.append(str(sql))),
        )
        events.append("close connection")

    @asynccontextmanager
    async def read_session(**kwargs):
        assert kwargs["expire_on_commit"] is False
        events.append("open read session")
        yield read_db
        events.append("close read session")

    monkeypatch.setattr(routes, "AsyncSession", read_session)
    db = SimpleNamespace(bind=SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=connection))
    async with routes._flow_read_snapshot(db) as snapshot:
        assert snapshot is read_db
        events.append("project")
    events.append("provider")
    assert events == [
        "connect",
        "begin",
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
        "open read session",
        "project",
        "close read session",
        "end transaction",
        "close connection",
        "provider",
    ]


async def test_graph_ends_relational_snapshot_before_optional_activity(monkeypatch):
    from src.orchestration import routes

    active = False
    response = SimpleNamespace(nodes=[])

    @asynccontextmanager
    async def snapshot(_db):
        nonlocal active
        active = True
        yield object()
        active = False

    async def provider(**_kwargs):
        assert not active
        return {}

    monkeypatch.setattr(routes, "_flow_read_snapshot", snapshot)
    monkeypatch.setattr(routes, "_flow_graph_core", AsyncMock(return_value=response))
    monkeypatch.setattr(routes, "load_story_execution", provider)
    access = SimpleNamespace(check_permission=AsyncMock())
    result = await routes.get_flow_graph("flow", SimpleNamespace(org_id="org-alpha"), access, object())
    assert result is response
    access.check_permission.assert_awaited_once()


async def test_second_request_sees_committed_amendment_in_list_and_graph(session, app_with_router):
    compiled = await compile_proposal(session, fixtures.base_proposal(), fixtures.approval())
    await session.commit()
    async with client_for(app_with_router) as client:
        before = await client.get("/orchestration/flows?q=demo-flow&limit=1")
        before_graph = await client.get(f"/orchestration/flows/{compiled.flow_id}")
        assert before.status_code == before_graph.status_code == 200
        initial_nodes = before.json()["flows"][0]["total_nodes"]
        assert len(before_graph.json()["nodes"]) == initial_nodes
        await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
        await session.commit()
        after = await client.get("/orchestration/flows?q=demo-flow&limit=1")
        graph = await client.get(f"/orchestration/flows/{compiled.flow_id}")
        assert after.status_code == graph.status_code == 200
        assert after.json()["flows"][0]["total_nodes"] == initial_nodes + 1
        assert len(graph.json()["nodes"]) == initial_nodes + 1
        assert after.json()["total"] == 1
        assert sum(after.json()["status_counts"].values()) == 1


async def test_read_snapshot_preserves_empty_filtered_archived_and_paginated_lists(session, app_with_router):
    async with client_for(app_with_router) as client:
        empty = await client.get("/orchestration/flows")
        assert empty.status_code == 200 and empty.json()["total"] == 0
        assert empty.json()["flows"] == []

        compiled = await compile_proposal(session, fixtures.base_proposal(), fixtures.approval())
        await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
        archived = await seed_flow(session, slug="archived-owned-flow")
        archived.archived_at = datetime.now(UTC)
        await session.commit()

        active = await client.get("/orchestration/flows?q=demo-flow&limit=1")
        assert active.status_code == 200 and active.json()["total"] == 1
        assert active.json()["flows"][0]["id"] == compiled.flow_id
        all_flows = await client.get("/orchestration/flows?include_archived=true&limit=1")
        second_page = await client.get("/orchestration/flows?include_archived=true&limit=1&offset=1")
        assert all_flows.status_code == second_page.status_code == 200
        assert all_flows.json()["total"] == second_page.json()["total"] == 2
        assert {all_flows.json()["flows"][0]["id"], second_page.json()["flows"][0]["id"]} == {compiled.flow_id, archived.id}
        assert sum(second_page.json()["status_counts"].values()) == 2
        missing = await client.get("/orchestration/flows?include_archived=true&q=absent")
        assert missing.status_code == 200 and missing.json()["total"] == 0
        assert missing.json()["flows"] == []
        assert sum(missing.json()["status_counts"].values()) == 2
        graph = await client.get(f"/orchestration/flows/{compiled.flow_id}")
        assert graph.status_code == 200 and len(graph.json()["nodes"]) == active.json()["flows"][0]["total_nodes"]


async def test_concurrent_amendment_cannot_mix_rows_and_chips(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'flow-read.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def enable_wal(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA journal_mode=WAL")

    try:
        await _assert_concurrent_amendment(engine, monkeypatch, separate_sqlite=True)
    finally:
        await engine.dispose()


async def _assert_concurrent_amendment(engine, monkeypatch, *, separate_sqlite=False):
    from fastapi import FastAPI

    from src.orchestration import routes
    from src.shared.database import get_db

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        compiled = await compile_proposal(db, fixtures.base_proposal(), fixtures.approval())
        await db.commit()

    if separate_sqlite:
        original_snapshot = routes._flow_read_snapshot
        monkeypatch.setattr(routes, "_flow_read_snapshot", lambda db: original_snapshot(db, separate_sqlite=True))
    original_page = OrchestrationRepository.list_flows_page_with_aggregates
    amended = False

    async def read_then_amend(self, **kwargs):
        nonlocal amended
        page = await original_page(self, **kwargs)
        if not amended:
            async with factory() as writer:
                await amend_plan(writer, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
                flow = await OrchestrationRepository(writer).get_flow(org_id=fixtures.ORG_A, flow_id=compiled.flow_id)
                flow.archived_at = datetime.now(UTC)
                await writer.commit()
            amended = True
        return page

    monkeypatch.setattr(OrchestrationRepository, "list_flows_page_with_aggregates", read_then_amend)
    app = FastAPI()
    app.include_router(routes.router)

    async def override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    try:
        async with client_for(app) as client:
            first = await client.get("/orchestration/flows")
            assert first.status_code == 200, first.text
            assert amended
            assert first.json()["total"] == 1
            assert first.json()["flows"][0]["total_nodes"] == 3
            assert first.json()["status_counts"]["archived"] == 0
            second = await client.get("/orchestration/flows?include_archived=true")
            assert second.status_code == 200, second.text
            assert second.json()["total"] == 1
            assert second.json()["flows"][0]["total_nodes"] == 4
            assert second.json()["status_counts"]["archived"] == 1
            graph = await client.get(f"/orchestration/flows/{compiled.flow_id}")
            assert graph.status_code == 200, graph.text
            assert len(graph.json()["nodes"]) == 4
    finally:
        monkeypatch.undo()


@pytest.fixture
async def postgres_session():
    url = os.environ.get("ADP_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("requires an existing isolated PostgreSQL fixture supplied by the test owner")
    if not url.startswith("postgresql+asyncpg://"):
        pytest.fail("ADP_TEST_POSTGRES_URL must select an isolated asyncpg PostgreSQL fixture")
    schema = f"adp_7772_{uuid4().hex}"
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            yield db
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest.fixture
def postgres_app(postgres_session):
    from fastapi import FastAPI

    from src.orchestration import routes
    from src.shared.database import get_db

    app = FastAPI()
    app.include_router(routes.router)

    async def override_db():
        yield postgres_session

    app.dependency_overrides[get_db] = override_db
    return app


async def test_postgres_bounded_lineage_queries(postgres_session, postgres_app):
    await test_bounded_lineage_queries_cover_rows_chips_waves_and_graph(postgres_session, postgres_app)


@pytest.mark.parametrize("corruption", ["missing_receipt", "foreign_receipt", "missing_predecessor"])
async def test_postgres_lineage_refusals(postgres_session, postgres_app, corruption):
    await test_lineage_refusals_do_not_grant_stalled_state(postgres_session, postgres_app, corruption)


async def test_postgres_hop_boundaries(postgres_session, postgres_app):
    await test_lineage_refuses_101_hops_but_not_99_or_100(postgres_session, postgres_app)


async def test_postgres_candidate_overflow(postgres_session, postgres_app):
    await test_candidate_overflow_does_not_poison_smaller_page_waves(postgres_session, postgres_app)


async def test_postgres_plan_receipt_overflow(postgres_session, postgres_app):
    await test_plan_receipt_overflow_refuses_tenant_but_keeps_complete_page(postgres_session, postgres_app)


@pytest.mark.parametrize("hops", [1, 10, 30])
async def test_postgres_bounded_multi_hop_lineage(postgres_session, postgres_app, hops):
    await test_bounded_multi_hop_lineage_queries(postgres_session, postgres_app, hops)


async def test_postgres_read_after_amendment(postgres_session, postgres_app):
    await test_second_request_sees_committed_amendment_in_list_and_graph(postgres_session, postgres_app)


async def test_postgres_list_filters(postgres_session, postgres_app):
    await test_read_snapshot_preserves_empty_filtered_archived_and_paginated_lists(postgres_session, postgres_app)


async def test_postgres_concurrent_amendment_on_configured_fixture(postgres_session, monkeypatch):
    await _assert_concurrent_amendment(postgres_session.bind, monkeypatch)


@pytest.mark.parametrize("hops", [1, 10, 30])
async def test_bounded_multi_hop_lineage_queries(session, app_with_router, hops):
    first_flow_id = None
    first_story_id = None
    for flow_index in range(20):
        slug = f"scenario-{flow_index:02d}"
        proposal = fixtures.base_proposal(flow=slug)
        compiled = await compile_proposal(session, proposal, fixtures.approval())
        story = await session.scalar(
            select(OrchestrationNode).where(OrchestrationNode.flow_id == compiled.flow_id, OrchestrationNode.node_ref == "story-a")
        )
        story.state, story.attempts = "running", 1
        await session.commit()
        await execution(session, story, accepted_plan_version=1, status="blocked", block_code="human_input_required")
        await amend_plan(
            session,
            flow_id=compiled.flow_id,
            proposal=fixtures.amended_proposal(flow=slug, extra_gate=False),
            actor=fixtures.amender(),
        )
        await session.commit()
        if flow_index == 0:
            first_flow_id, first_story_id = compiled.flow_id, story.id
            current = await session.scalar(
                select(OrchestrationAcceptedPlan).where(
                    OrchestrationAcceptedPlan.flow_id == compiled.flow_id, OrchestrationAcceptedPlan.superseded_at.is_(None)
                )
            )
            for version in range(3, hops + 2):
                current.superseded_at = datetime.now(UTC)
                decision = OrchestrationDecision(
                    org_id=fixtures.ORG_A,
                    flow_id=compiled.flow_id,
                    kind="plan_amended",
                    actor_id="owner",
                    actor_role="org_admin",
                    actor_kind="human",
                    reason="unchanged node definition",
                )
                session.add(decision)
                await session.flush()
                successor = OrchestrationAcceptedPlan(
                    org_id=fixtures.ORG_A,
                    flow_id=compiled.flow_id,
                    version=version,
                    plan_document=current.plan_document,
                    plan_hash=current.plan_hash,
                    accepted_by_decision_id=decision.id,
                )
                session.add(successor)
                await session.commit()
                current = successor
        flow = await OrchestrationRepository(session).get_flow(org_id=fixtures.ORG_A, flow_id=compiled.flow_id)
        for node_index in range(96):
            await seed_node(session, flow, node_ref=f"extra-{node_index:03d}")
        await session.commit()

    statements, stop = request_statement_recorder(session)
    try:
        async with client_for(app_with_router) as client:
            listing = await client.get("/orchestration/flows?limit=20")
            list_sql = list(statements)
            graph = await client.get(f"/orchestration/flows/{first_flow_id}")
    finally:
        stop()
    assert listing.status_code == graph.status_code == 200
    assert listing.json()["total"] == 20
    assert len(listing.json()["flows"]) == 20
    assert all(flow["total_nodes"] == 100 for flow in listing.json()["flows"])
    assert listing.json()["status_counts"]["attention_needed"] == 20
    assert next(node for node in graph.json()["nodes"] if node["id"] == first_story_id)["display_state"] == "stalled"
    list_lineage = lineage_statements(list_sql)
    graph_lineage = lineage_statements(statements[len(list_sql) :])
    other_sql = len(statements) - len(list_lineage) - len(graph_lineage)
    assert len(list_lineage) == 3, (hops, list_lineage)
    assert len(graph_lineage) == 3, (hops, graph_lineage)
    assert other_sql > 0
