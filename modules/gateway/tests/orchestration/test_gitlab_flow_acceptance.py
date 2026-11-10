"""Unsupported adapters must be refused before acceptance writes any state."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.orchestration.compile import ApprovalContext, ProposalRejectedError, compile_proposal
from src.orchestration.executor_assignment import ExecutorAssignment
from src.orchestration.gitlab_flow import acceptance_violations
from src.orchestration.repository_connection import RepositoryConnection
from src.orchestration.state import ActorKind
from tests.orchestration import test_proposed_policy_activation as activation
from tests.orchestration.test_compile import valid_proposal

session = activation.session
registrar = activation.registrar
access = activation.access
provider_repository_identity = activation.provider_repository_identity


def proposal():
    plan = valid_proposal()
    node = plan.nodes[0]
    node.repository_connection = RepositoryConnection(provider="gitlab", instance="https://gitlab.example.test", project_id=27)
    node.repository_identity = "acme/service"
    node.provider_repository_id = 27
    node.executor = ExecutorAssignment(kind="agent", role="develop", persona="agent-codex-developer")
    return plan


def test_code_flow_with_human_evaluation_remains_supported():
    assert acceptance_violations(proposal()) == []


@pytest.mark.parametrize("persona", [None, "developer", "agent-codex-operations"])
def test_unsupported_and_implicit_executors_are_actionable(persona):
    plan = proposal()
    plan.nodes[0].executor = (
        None
        if persona is None
        else ExecutorAssignment(kind="agent", role="operate" if persona.endswith("operations") else "develop", persona=persona)
    )
    assert [v.rule for v in acceptance_violations(plan)] == ["gitlab_executor_unavailable"]


def test_deployment_scope_requires_explicit_code_boundary():
    plan = proposal()
    plan.execution_policy = SimpleNamespace(environment_connection_ids=[], allowed_actions=["develop", "merge", "deploy"], human_gates={})
    assert [v.rule for v in acceptance_violations(plan)] == ["gitlab_deployment_unavailable"]
    plan.nodes[0].delivery_mode = "code_only"
    plan.nodes[0].evidence_expectations = ["verified-merge"]
    assert acceptance_violations(plan) == []


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_machine_evaluation_requires_same_native_provider(provider):
    plan = proposal()
    connection = plan.nodes[0].repository_connection.model_dump(mode="json")
    plan.nodes[2].evaluation = {
        "evidence_schema": "repository-evaluation/v1",
        "runner": {"repository_connection": {**connection, "provider": provider}},
    }
    assert [v.rule for v in acceptance_violations(plan)] == ([] if provider == "gitlab" else ["gitlab_evaluation_unavailable"])


@pytest.mark.parametrize("enabled", [False, True])
async def test_acceptance_rejects_before_opening_transaction(monkeypatch, enabled):
    monkeypatch.setenv("ADP_GITLAB_FLOW_ENABLED", str(enabled).lower())
    plan = proposal()
    plan.nodes[0].executor = None
    session = Mock()
    approval = ApprovalContext(org_id=plan.org_id, actor_id="human", actor_role="org_admin", actor_kind=ActorKind.HUMAN, reason="Reviewed")
    with pytest.raises(ProposalRejectedError) as caught:
        await compile_proposal(session, plan, decision=approval)
    expected = "gitlab_executor_unavailable" if enabled else "gitlab_flow_unavailable"
    assert expected in [v.rule for v in caught.value.violations]
    assert session.mock_calls == []


@pytest.mark.parametrize("enabled", [False, True])
async def test_bound_draft_gate_cannot_bypass_execution_readiness(session, registrar, access, monkeypatch, enabled):
    from src.orchestration.compile import PolicyNotAcceptableError
    from src.orchestration.repository import OrchestrationRepository

    plan = activation.gateless_proposal()
    story = next(node for node in plan.nodes if node.kind == "story")
    story.repository_connection = RepositoryConnection(provider="gitlab", instance="https://gitlab.example.test", project_id=27)
    story.provider_repository_id = 27
    story.executor = None
    result, _ = await activation.register_policy_bearing_draft(session, registrar, proposal=plan)
    repo = OrchestrationRepository(session)
    nodes = await activation.nodes_by_ref(session)
    gate = nodes[activation.ACCEPTANCE_GATE_REF]
    current = await repo.get_accepted_plan(org_id=activation.ORG_A, flow_id=result.flow_id)
    monkeypatch.setenv("ADP_GITLAB_FLOW_ENABLED", str(enabled).lower())
    expected = "gitlab_executor_unavailable" if enabled else "gitlab_flow_unavailable"
    with pytest.raises(PolicyNotAcceptableError, match=expected):
        async with session.begin_nested():
            await activation.answer_acceptance_gate(session, access, node_id=gate.id, expected_plan_hash=current.plan_hash)
    await session.refresh(gate)
    assert gate.state == "awaiting_gate"
    assert len(await activation.plan_versions(session)) == 1
    assert (await activation.load_in_force_policy(session, org_id=activation.ORG_A, flow_id=result.flow_id)).policy is None
