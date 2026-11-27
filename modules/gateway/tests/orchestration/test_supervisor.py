"""Flow-wide supervision remains optional and cannot alter accepted delivery."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.orchestration import supervisor as engine
from src.orchestration.models import OrchestrationNode
from src.orchestration.supervisor_contract import Guidance, guidance_text, schedule_state
from src.orchestration.supervisor_models import FlowSupervisor, SupervisorCheck
from tests.orchestration import test_controls as fixtures
from tests.orchestration.test_controls import ORG_A, seed_flow

session = fixtures.session


def test_schedule_distinguishes_disabled_paused_active_and_overdue():
    now = datetime.now(UTC)
    args = dict(enabled=True, paused=False, complete=False, active=False, next_check_at=now + timedelta(minutes=10), now=now)
    assert schedule_state(**args) == "monitoring"
    assert schedule_state(**{**args, "enabled": False}) == "off"
    assert schedule_state(**{**args, "paused": True}) == "paused"
    assert schedule_state(**{**args, "complete": True}) == "complete"
    assert schedule_state(**{**args, "next_check_at": now - timedelta(seconds=1)}) == "overdue"
    assert schedule_state(**{**args, "active": True}) == "checking"


def test_guidance_keeps_context_on_existing_branch_and_preserves_scope():
    guidance = Guidance(
        node_id="node", run_id="run", reason="Repeated same failing test", instruction="Check the fixture input", context="One test remains"
    )
    text = guidance_text(guidance, flow_id="flow", check_id="check")
    assert ".adp/supervisor/flow/node.md" in text
    assert "existing work branch" in text
    assert "accepted scope" in text


def test_stall_trigger_changes_only_for_new_incident():
    ordinary = {"nodes": [{"node_id": "n", "attempt": 1, "state": "pending"}]}
    assert engine.event_key(ordinary) is None
    stalled = {"nodes": [{"node_id": "n", "attempt": 1, "state": "failed"}]}
    first = engine.event_key(stalled)
    assert first == engine.event_key(stalled)
    stalled["nodes"][0]["attempt"] = 2
    assert engine.event_key(stalled) != first


async def test_disabled_supervisor_never_reads_evidence_or_reserves_spend(session, monkeypatch):
    flow = await seed_flow(session)
    supervisor = FlowSupervisor(flow_id=flow.id, org_id=ORG_A, enabled=False, owner_id="human-1", revision=1)
    session.add(supervisor)
    await session.commit()
    read = AsyncMock()
    monkeypatch.setattr(engine, "evidence", read)
    assert await engine.prepare(session, flow, supervisor, now=datetime.now(UTC)) is None
    read.assert_not_awaited()
    assert flow.execution_paused is True


@pytest.mark.parametrize("owner_cap,expected", [(100, 10), (2, 2)])
async def test_one_active_check_across_multiple_nodes_and_repeated_ticks(session, monkeypatch, owner_cap, expected):
    flow = await seed_flow(session)
    flow.execution_paused = False
    monkeypatch.setattr(
        "src.agentauth.task_admission_routes.get_admission",
        lambda: SimpleNamespace(
            policies=SimpleNamespace(
                get=lambda **kwargs: {"status": "active", "allowed_personas": [engine.PERSONA], "limits": {"max_usd_per_task": owner_cap}}
            )
        ),
    )
    supervisor = FlowSupervisor(flow_id=flow.id, org_id=ORG_A, enabled=True, owner_id="human-1", revision=1)
    session.add(supervisor)
    for name in ("a", "b"):
        session.add(
            OrchestrationNode(
                org_id=ORG_A, flow_id=flow.id, epic_ref="E", wave_ref="W", node_ref=name, kind="story", title=name, state="running", attempts=1
            )
        )
    await session.commit()
    monkeypatch.setattr(engine, "live_scope", AsyncMock(return_value=SimpleNamespace(plan_version=1)))
    monkeypatch.setattr(
        engine,
        "evidence",
        AsyncMock(
            return_value={
                "nodes": [
                    {"node_id": "a", "state": "running", "attempt": 1, "run_id": "run-a"},
                    {"node_id": "b", "state": "running", "attempt": 1, "run_id": "run-b"},
                ]
            }
        ),
    )
    reserve = AsyncMock()
    monkeypatch.setattr(engine, "reserve_check", reserve)
    first = await engine.prepare(session, flow, supervisor, now=datetime.now(UTC))
    second = await engine.prepare(session, flow, supervisor, now=datetime.now(UTC))
    assert first.id == second.id == supervisor.active_check_id
    assert len(list(await session.scalars(select(SupervisorCheck)))) == 1
    reserve.assert_not_awaited()  # Admission reserves only after the check is durable.
    assert len(first.submit["inputs"]["flow"]["nodes"]) == 2
    assert first.charged_usd == Decimal(expected)


async def test_default_opus_check_can_reserve_the_actual_provider_quote(monkeypatch):
    from src.orchestration.provider_quotes import quote_request
    from src.orchestration.supervisor_contract import DEFAULT_MODEL, MAX_CHECK_USD

    # Exercise the real published model/context and quote adapter. A tiny
    # prompt still reserves full context; a USD 1 cap failed live admission.
    monkeypatch.setattr(
        "src.budget.pricing_v2_reader.cached_rate_state",
        lambda: SimpleNamespace(rows=(), source="bundled-test", generation_id=0, pointer_revision=0),
    )
    quote = await quote_request(
        json.dumps(
            {
                "model": DEFAULT_MODEL,
                "max_tokens": engine.LIMITS["max_output_tokens_per_turn"],
                "messages": [{"role": "user", "content": "Assess the supplied flow."}],
            }
        ).encode(),
        "/v1/messages",
    )
    assert quote.max_input_tokens == 1_000_000
    assert Decimal(1) < quote.total_usd <= Decimal(MAX_CHECK_USD)


async def test_prepared_check_cancelled_when_supervision_disabled(session):
    flow = await seed_flow(session)
    supervisor = FlowSupervisor(flow_id=flow.id, org_id=ORG_A, enabled=False, owner_id="human-1", revision=2, active_check_id="check")
    check = SupervisorCheck(
        id="check",
        org_id=ORG_A,
        flow_id=flow.id,
        owner_id="human-1",
        setting_revision=1,
        plan_version=1,
        trigger="scheduled",
        status="prepared",
        submit={},
    )
    session.add_all([supervisor, check])
    await session.commit()
    await engine.reconcile(session, flow, supervisor, check, now=datetime.now(UTC))
    assert check.status == "cancelled"
    assert supervisor.active_check_id is None
    assert check.task_id is None
