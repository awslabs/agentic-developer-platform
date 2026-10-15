"""Superseding a node closes its execution lane and frees its issue for the successor.

Production shape (cos-runtime COS-S15, 2026-10-15 13:08Z): the owner split the story by
amendment. The superseding node went ``ready`` but every dispatch was refused
``held_lease_lapsed``: the retired node's claim was still held by a reviewer run that had
already vanished, and its execution still owed a review continuation nothing could
discharge because ``SUPERSEDED`` has no outgoing transition.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.orchestration.amend import _settle_superseded_lanes, amend_plan
from src.orchestration.execution_state import ExecutionStatus
from src.orchestration.models import OrchestrationExecution, OrchestrationWorkClaim
from src.orchestration.state import NodeState
from tests.orchestration import test_amend as amend_tests
from tests.orchestration.test_dispatch_pass import engine as engine_fixture
from tests.orchestration.test_dispatch_pass import session as session_fixture
from tests.orchestration.test_dispatch_pass import session_factory as session_factory_fixture
from tests.orchestration.test_refused_start_settlement import _running_story

engine = engine_fixture
session_factory = session_factory_fixture
session = session_fixture


async def _superseded_story(session):
    node, run_id = await _running_story(session)
    node.state = NodeState.SUPERSEDED.value
    await session.flush()
    return node, run_id


async def _rows(session, node):
    execution = (await session.scalars(select(OrchestrationExecution).where(OrchestrationExecution.node_id == node.id))).one()
    claim = (await session.scalars(select(OrchestrationWorkClaim).where(OrchestrationWorkClaim.owner_ref == node.flow_id))).one()
    return execution, claim


async def test_a_dead_run_lane_is_concluded_and_its_claim_released(session, monkeypatch):
    monkeypatch.setattr("src.orchestration.amend.run_is_live", AsyncMock(return_value=False))
    node, run_id = await _superseded_story(session)

    assert await _settle_superseded_lanes(session, [node], org_id=node.org_id, created_version=2) == 1

    execution, claim = await _rows(session, node)
    assert execution.status == ExecutionStatus.CONCLUDED.value
    assert claim.state == "released" and claim.release_reason == "abandoned" and claim.active_run_id is None
    assert claim.release_reason == "abandoned"  # release_work records the evidence; the successor address admits a fresh generation


async def test_a_live_worker_keeps_its_claim_but_the_lane_is_closed(session, monkeypatch):
    """The still-running worker's own terminal report releases a claim whose execution has concluded."""
    monkeypatch.setattr("src.orchestration.amend.run_is_live", AsyncMock(return_value=True))
    node, run_id = await _superseded_story(session)

    await _settle_superseded_lanes(session, [node], org_id=node.org_id, created_version=2)

    execution, claim = await _rows(session, node)
    assert execution.status == ExecutionStatus.CONCLUDED.value
    assert claim.state == "held" and claim.active_run_id == run_id


async def test_a_node_without_an_execution_is_left_alone(session, monkeypatch):
    monkeypatch.setattr("src.orchestration.amend.run_is_live", AsyncMock(return_value=False))
    from tests.orchestration.test_dispatch_pass import _make_flow, _make_node, _make_org

    await _make_org(session)
    flow = await _make_flow(session, slug="bare")
    node = await _make_node(session, flow, node_ref="bare", issue_ref="1")
    node.state = NodeState.SUPERSEDED.value
    assert await _settle_superseded_lanes(session, [node], org_id=node.org_id, created_version=2) == 0


@pytest.mark.asyncio
async def test_amend_plan_settles_exactly_the_nodes_it_superseded(monkeypatch):
    """Wiring: only newly superseded nodes reach the lane settlement, once, with the new version."""
    seen = {}

    async def record(session, nodes, *, org_id, created_version):
        seen["refs"] = sorted(node.node_ref for node in nodes)
        seen["version"] = created_version
        return len(nodes)

    monkeypatch.setattr("src.orchestration.amend._settle_superseded_lanes", record)
    async for db in amend_tests.session.__wrapped__():  # reuse the SQLite fixture body
        approval, amender = amend_tests.approval.__wrapped__(), amend_tests.amender.__wrapped__()
        original = await amend_tests.compile_original(db, approval)
        await amend_plan(db, original.flow_id, amend_tests.amended_proposal(), amender)
        assert seen == {"refs": ["story-b"], "version": 2}
        # An identical re-amendment is a no-op (nothing written, nothing settled).
        seen.clear()
        await amend_plan(db, original.flow_id, amend_tests.amended_proposal(), amender)
        assert seen == {}


async def test_a_lane_that_cannot_be_released_yet_does_not_reject_the_amendment(session, monkeypatch, caplog):
    """Production 2026-10-15 14:50Z: every amendment on two flows was refused with
    "could not release the work claim of superseded node …: continuation_outstanding" while a
    stale lane awaited the sweep. The settlement is best effort; the sweep owns the retry."""
    import logging

    from src.orchestration.execution_state import ExecutionIdentity
    from src.orchestration.handoff import handoff_receipt_ref

    monkeypatch.setattr("src.orchestration.amend.run_is_live", AsyncMock(return_value=False))
    monkeypatch.setattr(
        "src.orchestration.execution_store.advance_execution", AsyncMock(return_value=SimpleNamespace(kind=None, reason="simulated_refusal"))
    )
    node, run_id = await _superseded_story(session)
    execution, claim = await _rows(session, node)
    identity = ExecutionIdentity(
        node.org_id, node.id, execution.cycle, execution.accepted_plan_version, execution.claim_id, execution.claim_generation
    )
    execution.handoff_receipt_ref = handoff_receipt_ref(identity, execution.id)  # a continuation the release guard will see
    await session.flush()

    with caplog.at_level(logging.WARNING, logger="bedrockgateway.orchestration.amend"):
        settled = await _settle_superseded_lanes(session, [node], org_id=node.org_id, created_version=2)

    assert settled == 0
    execution, claim = await _rows(session, node)
    assert claim.state == "held"  # untouched; the sweep will close and release it
    assert any("could not" in record.getMessage() for record in caplog.records)
