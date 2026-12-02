"""The scheduled post-commit service acts only on accepted, passing closures."""

import asyncio
import hashlib
import json
import time
from datetime import UTC, datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, select, text

from src.orchestration import devlake_completion as completion
from src.orchestration import devlake_completion_pass as service
from src.orchestration import devlake_completion_service as routes
from src.orchestration.compile import plan_hash as accepted_plan_hash
from src.orchestration.proposal import LoopProposal
from src.orchestration.repository_evaluation_diagnostics import ACTOR
from tests.orchestration import test_devlake_completion as native_tests

binding = native_tests.binding


class Factory:
    def __init__(self, session):
        self.session = session
        if not hasattr(session, "get"):
            session.get = AsyncMock(return_value=SimpleNamespace(plan_created_at=None, plan_id=None))
        if not hasattr(session, "commit"):
            session.commit = AsyncMock()

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_args):
        return None


def test_cursor_migration_seeds_singleton():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration_path = Path(__file__).resolve().parents[2] / "alembic/versions/183_devlake_completion_cursor.py"
    spec = spec_from_file_location("devlake_completion_cursor_migration", migration_path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
            assert connection.scalar(text("SELECT count(*) FROM orchestration_completion_cursor")) == 1
            assert connection.scalar(text("SELECT id FROM orchestration_completion_cursor")) == 1
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_legacy_plan_never_reads_decisions_or_writes(monkeypatch):
    session = SimpleNamespace(scalars=AsyncMock(return_value=[SimpleNamespace(plan_document={"nodes": []})]), scalar=AsyncMock())
    writer = AsyncMock()
    monkeypatch.setattr(service, "close_one", writer)
    assert await service.run_completion_pass(Factory(session)) == {"completed": 0, "errors": 0}
    session.scalar.assert_not_called()
    writer.assert_not_called()


@pytest.mark.asyncio
async def test_passing_service_contract_is_read_before_two_scoped_writes(monkeypatch):
    address = "flow/epic/w03-closure/closure-evidence"
    plan = SimpleNamespace(
        id="plan-id",
        created_at=datetime.now(UTC),
        org_id="tenant",
        flow_id="flow-id",
        plan_hash="a" * 64,
        plan_document={"post_verdict_completion": {"closure_address": address}},
    )
    flow = SimpleNamespace(slug="flow", execution_paused=False, state="running")
    node = SimpleNamespace(id="node")
    selected = {
        "workflow_path": ".github/workflows/insights-poc-finalize.yml",
        "source_revision": "b" * 40,
        "definition_revision": "c" * 40,
        "run_id": 7,
        "run_attempt": 2,
    }
    decision = SimpleNamespace(id="decision", reason=json.dumps({"receipt": {"workflows": [selected]}}), actor_id=ACTOR)
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[plan]), scalar=AsyncMock(side_effect=[plan, flow, node, decision]), rollback=AsyncMock()
    )
    inspected = AsyncMock(return_value={"accepted_issue_bindings": [{"issue_number": 11}, {"issue_number": 12}]})

    async def slow_write(*_args, **_kwargs):
        await asyncio.sleep(0.02)
        return {"status": "closed"}

    writer = AsyncMock(side_effect=slow_write)
    monkeypatch.setattr(service, "PLAN_TIMEOUT_SECONDS", 0.001)
    monkeypatch.setattr(service, "preview", inspected)
    monkeypatch.setattr(service, "close_one", writer)
    assert await service.run_completion_pass(Factory(session)) == {"completed": 2, "errors": 0}
    assert inspected.await_args.kwargs["require_service"] is True
    assert isinstance(inspected.await_args.kwargs["provider"], service._BoundedProvider)
    assert [call.args[3].issue_number for call in writer.await_args_list] == [11, 12]
    assert all(call.kwargs["service_completion"] is True for call in writer.await_args_list)
    assert all(call.kwargs["write_provider"].deadline == call.kwargs["read_provider"].deadline for call in writer.await_args_list)
    session.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_service_write_does_not_attempt_second_issue(monkeypatch):
    address = "flow/epic/w03-closure/closure-evidence"
    plan = SimpleNamespace(
        id="plan-id",
        created_at=datetime.now(UTC),
        org_id="tenant",
        flow_id="flow-id",
        plan_hash="a" * 64,
        plan_document={"post_verdict_completion": {"closure_address": address}},
    )
    flow = SimpleNamespace(slug="flow", execution_paused=False, state="running")
    node = SimpleNamespace(id="node")
    selected = {
        "workflow_path": ".github/workflows/insights-poc-finalize.yml",
        "source_revision": "b" * 40,
        "definition_revision": "c" * 40,
        "run_id": 7,
        "run_attempt": 2,
    }
    decision = SimpleNamespace(id="decision", reason=json.dumps({"receipt": {"workflows": [selected]}}))
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[plan]), scalar=AsyncMock(side_effect=[plan, flow, node, decision]), rollback=AsyncMock()
    )
    monkeypatch.setattr(service, "preview", AsyncMock(return_value={"accepted_issue_bindings": [{"issue_number": 11}, {"issue_number": 12}]}))
    writer = AsyncMock(side_effect=ValueError("unknown write"))
    monkeypatch.setattr(service, "close_one", writer)
    assert await service.run_completion_pass(Factory(session)) == {"completed": 0, "errors": 1}
    writer.assert_awaited_once()
    session.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_sqlite_discovery_leaves_legacy_plan_inert_and_isolates_opt_in():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.orchestration.models import OrchestrationAcceptedPlan, OrchestrationCompletionCursor, OrchestrationFlow
    from src.shared.models.base import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add(OrchestrationCompletionCursor(id=1))
            for index, document in enumerate(({"nodes": []}, {"post_verdict_completion": {"closure_address": "changed"}})):
                flow = OrchestrationFlow(org_id="tenant", slug=f"flow-{index}", title="Test", execution_paused=False, state="running")
                session.add(flow)
                await session.flush()
                session.add(OrchestrationAcceptedPlan(org_id="tenant", flow_id=flow.id, version=1, plan_document=document, plan_hash="a" * 64))
            await session.commit()
        assert await service.run_completion_pass(factory) == {"completed": 0, "errors": 0}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_service_pass_caps_candidate_work_and_surfaces_backlog(monkeypatch):
    plans = [
        SimpleNamespace(
            id=f"plan-{index}",
            created_at=datetime.now(UTC),
            org_id="tenant",
            flow_id=f"flow-{index}",
            plan_document={"post_verdict_completion": {"closure_address": "flow/epic/w03-closure/closure-evidence"}},
        )
        for index in range(service.MAX_PLANS + 1)
    ]
    session = SimpleNamespace(scalars=AsyncMock(return_value=plans), scalar=AsyncMock(return_value=None), rollback=AsyncMock())
    writer = AsyncMock()
    monkeypatch.setattr(service, "close_one", writer)
    assert await service.run_completion_pass(Factory(session)) == {"completed": 0, "errors": 0}
    assert session.scalar.await_count == service.MAX_PLANS
    writer.assert_not_awaited()


@pytest.mark.asyncio
async def test_persisted_cursor_advances_past_finished_and_earlier_eligible_plans(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.orchestration.models import (
        OrchestrationAcceptedPlan,
        OrchestrationCompletionCursor,
        OrchestrationDecision,
        OrchestrationFlow,
        OrchestrationNode,
    )
    from src.shared.models.base import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    selected = {
        "workflow_path": ".github/workflows/insights-poc-finalize.yml",
        "source_revision": "b" * 40,
        "definition_revision": "c" * 40,
        "run_id": 7,
        "run_attempt": 2,
    }
    visited = []

    async def inspect(_session, _org_id, flow_id, _body, **_kwargs):
        visited.append(flow_id)
        return {"accepted_issue_bindings": [{"issue_number": 11}]}

    monkeypatch.setattr(service, "preview", inspect)
    monkeypatch.setattr(service, "close_one", AsyncMock(return_value={"status": "closed"}))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            session.add(OrchestrationCompletionCursor(id=1))
            for index, state in enumerate(("finished", "running", "running", "running", "running")):
                slug = f"flow-{index}"
                flow = OrchestrationFlow(org_id="tenant", slug=slug, title="Test", execution_paused=False, state=state)
                session.add(flow)
                await session.flush()
                address = f"{slug}/epic/w03-closure/closure-evidence"
                plan = OrchestrationAcceptedPlan(
                    org_id="tenant",
                    flow_id=flow.id,
                    version=1,
                    plan_hash="a" * 64,
                    plan_document={"post_verdict_completion": {"closure_address": address}},
                    created_at=datetime(2025, 1, index + 1, tzinfo=UTC),
                )
                session.add(plan)
                if index == 4:
                    continue
                node = OrchestrationNode(
                    org_id="tenant",
                    flow_id=flow.id,
                    epic_ref="epic",
                    wave_ref="w03-closure",
                    node_ref="closure-evidence",
                    kind="eval",
                    state="passed",
                    title="Closure",
                )
                session.add(node)
                await session.flush()
                session.add(
                    OrchestrationDecision(
                        org_id="tenant",
                        flow_id=flow.id,
                        node_id=node.id,
                        kind="result_observed",
                        actor_id=ACTOR,
                        actor_role="engine",
                        actor_kind="service",
                        reason=json.dumps({"receipt": {"workflows": [selected]}}),
                    )
                )
            await session.commit()
            plans = list(await session.scalars(select(OrchestrationAcceptedPlan).order_by(OrchestrationAcceptedPlan.created_at)))
            eligible_flows = [plan.flow_id for plan in plans[1:4]]
            documents = [plan.plan_document.copy() for plan in plans]

        assert await service.run_completion_pass(factory) == {"completed": 2, "errors": 0}
        assert visited == eligible_flows[:2]
        assert await service.run_completion_pass(factory) == {"completed": 2, "errors": 0}
        assert visited[2:4] == [eligible_flows[2], eligible_flows[0]]
        async with factory() as session:
            assert [
                plan.plan_document for plan in await session.scalars(select(OrchestrationAcceptedPlan).order_by(OrchestrationAcceptedPlan.created_at))
            ] == documents
            assert (await session.get(OrchestrationCompletionCursor, 1)).plan_id == plans[1].id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_provider_budget_only_cancels_provider_call():
    from src.orchestration.review_cycle import CycleBlockedError

    async def slow_request(*_args, **_kwargs):
        await asyncio.sleep(0.05)

    bounded = service._BoundedProvider(SimpleNamespace(request=slow_request), time.monotonic() + 0.001)
    with pytest.raises(CycleBlockedError, match="repository_evaluation_time_budget"):
        await bounded.request("binding", "GET", "/test")


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_change", [None, "incomplete", "changed_plan"])
async def test_scheduled_completion_hands_passing_receipt_to_scoped_consumer_without_repeating_write(monkeypatch, binding, receipt_change):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from src.orchestration.models import (
        OrchestrationAcceptedPlan,
        OrchestrationCompletionCursor,
        OrchestrationCompletionIntent,
        OrchestrationDecision,
        OrchestrationFlow,
        OrchestrationNode,
    )
    from src.shared.models.base import Base

    _, _, _, _, receipt, _, _ = binding
    proposal_path = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json"
    proposal = json.loads(proposal_path.read_text())
    proposal["org_id"] = "tenant"
    closure = next(row for row in proposal["nodes"] if row["address"].endswith("/w03-closure/closure-evidence"))
    targets = [row for row in proposal["nodes"] if row["address"].endswith(("/w02-pilot/pilot-evidence", "/w02-pilot/release-and-qualify"))]
    requirement = "accepted controlled requirement"
    requirement_revision = hashlib.sha256(requirement.encode()).hexdigest()
    for row in targets:
        row["requirement_revision"] = requirement_revision
    proposal["post_verdict_completion"] = {
        "kind": "devlake_post_verdict_issue_completion",
        "closure_address": closure["address"],
        "targets": [
            {
                "address": row["address"],
                "repository": row["repository_identity"],
                "provider_repository_id": row["provider_repository_id"],
                "issue_number": int(row["issue_ref"]),
                "requirement_revision": requirement_revision,
            }
            for row in targets
        ],
    }
    plan_hash = accepted_plan_hash(LoopProposal.model_validate(proposal))
    specification = completion.accepted_evaluation.return_value[1]
    issues = {int(row["issue_ref"]): "open" for row in targets}
    writes = []

    class ControlledProvider:
        async def request(self, connection, method, path, *, token=None, json=None):
            assert connection.org_id == "tenant"
            assert connection.repo == specification.runner.repository
            assert connection.provider_repository_id == specification.runner.repository_id
            if path == "/apps/completion":
                return SimpleNamespace(json=lambda: {"id": 1, "slug": "completion"})
            if path == "/users/completion[bot]":
                return SimpleNamespace(json=lambda: {"id": 51, "login": "completion[bot]", "type": "Bot"})
            if path == f"/repos/{connection.repo}" and method == "GET":
                return SimpleNamespace(json=lambda: {"id": connection.provider_repository_id, "full_name": connection.repo})
            number = int(path.rsplit("/", 1)[-1])
            assert number in issues
            if method == "PATCH":
                assert json == {"state": "closed"} and token == "controlled-token"
                writes.append(number)
                issues[number] = "closed"
            return SimpleNamespace(
                json=lambda: {
                    "id": number + 1000,
                    "number": number,
                    "repository_url": f"https://api.github.com/repos/{connection.repo}",
                    "html_url": f"https://github.com/{connection.repo}/issues/{number}",
                    "body": requirement,
                    "state": issues[number],
                    "closed_by": {"id": 51, "login": "completion[bot]", "type": "Bot"} if issues[number] == "closed" else None,
                    "updated_at": "2026-11-02T00:00:00Z",
                }
            )

        async def credentials(self, connection, *, write=False):
            assert write and connection.org_id == "tenant"
            return "controlled-token", 1

        async def repository(self, connection, token):
            assert token == "controlled-token" and connection.org_id == "tenant"

    provider = ControlledProvider()
    monkeypatch.setattr(service, "RepositoryEvidenceProvider", lambda: provider)
    monkeypatch.setattr(service, "EvaluationIssueProvider", lambda: provider)
    monkeypatch.setattr(routes, "resolve_installation_id", AsyncMock(return_value=101))
    monkeypatch.setattr(routes, "verified_original_inventory", AsyncMock(return_value=("e" * 64, "c" * 40)))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            flow = OrchestrationFlow(
                org_id="tenant", slug=closure["address"].split("/")[0], title="Campaign", execution_paused=False, state="running"
            )
            session.add(flow)
            await session.flush()
            _, epic_ref, wave_ref, node_ref = closure["address"].split("/")
            node = OrchestrationNode(
                org_id="tenant",
                flow_id=flow.id,
                epic_ref=epic_ref,
                wave_ref=wave_ref,
                node_ref=node_ref,
                kind="eval",
                state="passed",
                attempts=1,
                title="Closure",
            )
            session.add(node)
            await session.flush()
            receipt.update({"org_id": "tenant", "flow_id": flow.id, "node_id": node.id, "cycle": 1, "accepted_plan_hash": plan_hash})
            if receipt_change == "incomplete":
                receipt["mandatory_passed"] = False
            elif receipt_change == "changed_plan":
                receipt["accepted_plan_hash"] = "f" * 64
            decision = OrchestrationDecision(
                org_id="tenant",
                flow_id=flow.id,
                node_id=node.id,
                kind="result_observed",
                actor_id=ACTOR,
                actor_role="service",
                actor_kind="service",
                reason=json.dumps({"action": "repository_evaluation", "receipt": receipt}),
            )
            session.add(decision)
            await session.flush()
            plan = OrchestrationAcceptedPlan(
                org_id="tenant",
                flow_id=flow.id,
                version=2,
                plan_hash=plan_hash,
                plan_document=proposal,
                accepted_by_decision_id="approved",
            )
            session.add_all([plan, OrchestrationCompletionCursor(id=1)])
            await session.commit()
        monkeypatch.setattr(completion, "accepted_evaluation", AsyncMock(return_value=(plan, specification, closure["address"])))
        monkeypatch.setattr(routes, "accepted_evaluation", AsyncMock(return_value=(plan, specification, closure["address"])))
        if receipt_change:
            assert await service.run_completion_pass(factory) == {"completed": 0, "errors": 1}
            assert not writes and set(issues.values()) == {"open"}
            async with factory() as session:
                assert not list(await session.scalars(select(OrchestrationCompletionIntent)))
            return
        assert await service.run_completion_pass(factory) == {"completed": 2, "errors": 0}
        assert sorted(writes) == sorted(issues)
        assert set(issues.values()) == {"closed"}
        async with factory() as session:
            intents = list(await session.scalars(select(OrchestrationCompletionIntent)))
            assert {intent.issue_number for intent in intents} == set(issues)
            assert all(intent.status == "succeeded" and intent.receipt_ref == f"github/issues/{intent.issue_number}" for intent in intents)
        assert await service.run_completion_pass(factory) == {"completed": 0, "errors": 0}
        assert len(writes) == 2
    finally:
        await engine.dispose()
