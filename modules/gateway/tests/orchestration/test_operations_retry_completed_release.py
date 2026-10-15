"""An operations worker that completed and released its claim is still retried when its evidence is missing (#7826).

Production shape (adp-tools-platform X05b, 2026-10-15): the worker finished at 15:39Z and released
the issue claim as ``completed``; runtime verification had been held, so the results pass judged
``evidence_missing`` and chose the operations retry — then refused itself with "The failed worker
no longer owns the current delivery execution" because the released-claim rule only knew
``failed`` and ``abandoned``. The story sat in ``awaiting_merge`` for hours.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select

from src.orchestration.models import OrchestrationDecision, OrchestrationExecution, OrchestrationWorkClaim
from src.orchestration.policy_admission import AdmissionInputs
from src.orchestration.results import observe_results
from tests.orchestration.test_dispatch_pass import engine as engine_fixture
from tests.orchestration.test_dispatch_pass import session as session_fixture
from tests.orchestration.test_dispatch_pass import session_factory as session_factory_fixture
from tests.orchestration.test_policy_admission import _policy
from tests.orchestration.test_refused_start_settlement import _running_story

engine = engine_fixture
session_factory = session_factory_fixture
session = session_fixture


async def _completed_operations_run_without_evidence(session, monkeypatch, *, last_owner):
    monkeypatch.setenv("ADP_ENGINE_OPERATIONS_EXECUTOR", "true")
    node, run_id = await _running_story(session, claim_state="released", release_reason="completed")
    node.state = "awaiting_merge"
    dispatched = (
        await session.scalars(
            select(OrchestrationDecision).where(OrchestrationDecision.node_id == node.id, OrchestrationDecision.kind == "node_dispatched")
        )
    ).one()
    # Decisions are append-only: record the evidence-authority dispatch as a newer decision.
    session.add(
        OrchestrationDecision(
            org_id=node.org_id,
            flow_id=node.flow_id,
            node_id=node.id,
            kind="node_dispatched",
            actor_id="system:orchestration-dispatch",
            actor_role="engine",
            actor_kind="service",
            from_state="ready",
            to_state="running",
            reason=json.dumps({**json.loads(dispatched.reason), "conclusion_authority": "evidence"}),
        )
    )
    execution = (await session.scalars(select(OrchestrationExecution).where(OrchestrationExecution.node_id == node.id))).one()
    claim = await session.get(OrchestrationWorkClaim, execution.claim_id)
    if not last_owner:
        claim.claim_event_id = "orch:another-run"
    await session.flush()
    row = {
        "tenant_id": node.org_id,
        "engine_node_id": node.id,
        "engine_attempt": node.attempts,
        "status": "complete",
        "status_source": "authenticated_run_report",
        "terminal_outcome": "complete",
        "worker_started": True,
    }
    contract = SimpleNamespace(plan_version=1, node=SimpleNamespace(executor=SimpleNamespace(role="operate", persona="operations")))
    monkeypatch.setattr("src.orchestration.delivery_adoption.observe_historical_delivery", AsyncMock(return_value=None))
    monkeypatch.setattr("src.orchestration.results.run_result_for_assignment", AsyncMock(return_value=row))
    monkeypatch.setattr("src.orchestration.results.protected_failure_for_assignment", AsyncMock(return_value=None))
    monkeypatch.setattr("src.orchestration.policy_admission.load_in_force_policy", AsyncMock(return_value=AdmissionInputs(_policy(), 1)))
    monkeypatch.setattr("src.orchestration.operations_evidence.operational_expectations", AsyncMock(return_value=(contract, ("tools-platform",))))
    monkeypatch.setattr("src.orchestration.operations_evidence.observed_operations_evidence", AsyncMock(return_value=(None, "evidence_missing")))
    return node, run_id, execution


async def test_a_completed_worker_whose_evidence_is_missing_is_retried(session, monkeypatch):
    node, run_id, execution = await _completed_operations_run_without_evidence(session, monkeypatch, last_owner=True)

    report = await observe_results(session, run_store=object())

    await session.refresh(node)
    await session.refresh(execution)
    assert node.state == "failed", report.reasons
    assert execution.status == "concluded"
    settled = (
        await session.scalars(
            select(OrchestrationDecision).where(OrchestrationDecision.node_id == node.id, OrchestrationDecision.to_state == "failed")
        )
    ).first()
    payload = json.loads(settled.reason)
    assert payload["operations_retry"] is True and payload["run_id"] == run_id


async def test_a_claim_released_by_another_run_still_refuses_the_settlement(session, monkeypatch):
    node, run_id, execution = await _completed_operations_run_without_evidence(session, monkeypatch, last_owner=False)

    report = await observe_results(session, run_store=object())

    await session.refresh(node)
    assert node.state == "awaiting_merge" and report.waiting == 1
    assert "no longer owns" in report.reasons[node.id]
