"""An ordinary amendment keeps the execution authority of nodes it left untouched (#7535)."""

from sqlalchemy import select

from src.orchestration.amend import amend_plan
from src.orchestration.compile import compile_proposal
from src.orchestration.models import OrchestrationAcceptedPlan, OrchestrationNode
from src.orchestration.plan_lineage import PlanLineageResolver, ancestor_plan, execution_plan_matches, preserved_execution_pairs
from tests.orchestration import test_amendment_graph_safety as graph_safety
from tests.orchestration import test_pending_amendments as fixtures

session = fixtures.session


async def _node(session, flow_id, node_ref):
    return await session.scalar(select(OrchestrationNode).where(OrchestrationNode.flow_id == flow_id, OrchestrationNode.node_ref == node_ref))


async def _current(session, flow_id):
    return await session.scalar(
        select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.flow_id == flow_id, OrchestrationAcceptedPlan.superseded_at.is_(None))
    )


async def test_untouched_started_story_keeps_its_authority_across_an_ordinary_amendment(session):
    base = fixtures.base_proposal()
    compiled = await compile_proposal(session, base, fixtures.approval())
    story = await _node(session, compiled.flow_id, "story-a")
    story.state, story.attempts = "running", 1
    await session.commit()
    # Adds story-b feeding the eval; story-a's definition and prerequisites are unchanged.
    accepted = await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()
    assert accepted.plan_version == 2
    current = await _current(session, compiled.flow_id)
    bridged = await ancestor_plan(session, current, 1, node_id=story.id)
    assert bridged is not None and bridged.version == 1
    assert await execution_plan_matches(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=story.id, version=1, current_version=2)
    # The eval gained a prerequisite (story-b), so an execution admitted for it under v1 does not carry over.
    evaluation = await _node(session, compiled.flow_id, "eval")
    assert await ancestor_plan(session, current, 1, node_id=evaluation.id) is None
    assert not await execution_plan_matches(
        session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=evaluation.id, version=1, current_version=2
    )
    # Without a node there is nothing to prove preservation for.
    assert await ancestor_plan(session, current, 1) is None


async def test_preservation_is_transitive_across_several_ordinary_amendments(session):
    base = fixtures.base_proposal()
    compiled = await compile_proposal(session, base, fixtures.approval())
    story = await _node(session, compiled.flow_id, "story-a")
    story.state, story.attempts = "running", 1
    await session.commit()
    second = fixtures.amended_proposal(extra_gate=False)
    await amend_plan(session, flow_id=compiled.flow_id, proposal=second, actor=fixtures.amender())
    await session.commit()
    third = second.model_copy(deep=True)
    next(node for node in third.nodes if node.kind == "gate").title = "Deploy wave 2?"
    accepted = await amend_plan(session, flow_id=compiled.flow_id, proposal=third, actor=fixtures.amender())
    await session.commit()
    assert accepted.plan_version == 3
    current = await _current(session, compiled.flow_id)
    assert (await ancestor_plan(session, current, 1, node_id=story.id)).version == 1
    assert (await ancestor_plan(session, current, 2, node_id=story.id)).version == 2
    assert await execution_plan_matches(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=story.id, version=1, current_version=3)


async def test_preserved_pairs_bulk_load_and_reuse_without_hop_queries(session):
    from tests.orchestration.test_list_flows import statement_recorder
    from tests.orchestration.test_progress_projection import execution

    base = fixtures.base_proposal()
    compiled = await compile_proposal(session, base, fixtures.approval())
    story = await _node(session, compiled.flow_id, "story-a")
    evaluation = await _node(session, compiled.flow_id, "eval")
    story.state, story.attempts = "running", 1
    await session.commit()
    await execution(session, story, accepted_plan_version=1)
    await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()
    evaluation.state, evaluation.attempts = "running", 1
    await execution(session, evaluation, accepted_plan_version=1)
    await session.commit()

    resolver = PlanLineageResolver()
    statements, stop = statement_recorder(session)
    try:
        preserved = await preserved_execution_pairs(session, org_id=base.org_id, flow_ids=[compiled.flow_id], resolver=resolver)
        first_count = len(statements)
        repeated = await preserved_execution_pairs(session, org_id=base.org_id, flow_ids=[compiled.flow_id], resolver=resolver)
    finally:
        stop()

    assert preserved == repeated == [(story.id, 1)]
    assert first_count == len(statements) == 3, statements
    # The current plan can be large and must not be transferred once per run.
    assert "orchestration_accepted_plans.plan_document" not in statements[0]
    assert "orchestration_executions.progress_note" not in statements[0]


async def test_changed_definition_of_an_unstarted_node_breaks_its_own_lineage_only(session):
    base = graph_safety.evaluation_plan()
    compiled = await compile_proposal(session, base, fixtures.approval())
    story = await _node(session, compiled.flow_id, "story-a")
    story.state, story.attempts = "running", 1
    await session.commit()
    proposal = base.model_copy(deep=True)
    evaluation_node = next(node for node in proposal.nodes if node.kind == "eval")
    evaluation_node.criteria.append("new-requirement")
    evaluation_node.evaluation["criteria"].append({"criterion_id": "new-requirement", "kind": "api", "required": True})
    await amend_plan(session, flow_id=compiled.flow_id, proposal=proposal, actor=fixtures.amender())
    await session.commit()
    current = await _current(session, compiled.flow_id)
    evaluation = await _node(session, compiled.flow_id, "eval")
    assert await ancestor_plan(session, current, 1, node_id=evaluation.id) is None
    assert (await ancestor_plan(session, current, 1, node_id=story.id)).version == 1


async def test_the_approval_recorded_at_dispatch_keeps_authorizing_a_preserved_node(session):
    from src.orchestration.plan_lineage import approval_authorizes_node

    base = fixtures.base_proposal()
    compiled = await compile_proposal(session, base, fixtures.approval())
    story = await _node(session, compiled.flow_id, "story-a")
    story.state, story.attempts = "running", 1
    await session.commit()
    original = await _current(session, compiled.flow_id)
    root = original.accepted_by_decision_id
    assert root
    assert await approval_authorizes_node(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=story.id, decision_id=root)
    await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()
    # The newer approval supersedes the plan, not the running story's assignment.
    assert await approval_authorizes_node(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=story.id, decision_id=root)
    evaluation = await _node(session, compiled.flow_id, "eval")
    assert not await approval_authorizes_node(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=evaluation.id, decision_id=root)
    assert not await approval_authorizes_node(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=story.id, decision_id="unknown")


async def test_a_gate_approval_recorded_at_dispatch_keeps_authorizing_a_preserved_node(session):
    from src.orchestration.models import OrchestrationDecision
    from src.orchestration.plan_lineage import approval_authorizes_node

    base = fixtures.base_proposal()
    compiled = await compile_proposal(session, base, fixtures.approval())
    story = await _node(session, compiled.flow_id, "story-a")
    story.state, story.attempts = "running", 1
    gate = OrchestrationDecision(
        org_id=base.org_id,
        flow_id=compiled.flow_id,
        node_id=(await _node(session, compiled.flow_id, "deploy-gate")).id,
        kind="gate_approved",
        actor_id="human",
        actor_role="owner",
        actor_kind="human",
        reason="approved",
    )
    session.add(gate)
    await session.commit()
    # A gate approval roots dispatches but accepts no plan of its own.
    assert await approval_authorizes_node(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=story.id, decision_id=gate.id)
    await amend_plan(session, flow_id=compiled.flow_id, proposal=fixtures.amended_proposal(extra_gate=False), actor=fixtures.amender())
    await session.commit()
    assert await approval_authorizes_node(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=story.id, decision_id=gate.id)
    evaluation = await _node(session, compiled.flow_id, "eval")
    assert not await approval_authorizes_node(session, org_id=base.org_id, flow_id=compiled.flow_id, node_id=evaluation.id, decision_id=gate.id)
