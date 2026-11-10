"""Unsupported adapters must be refused before acceptance writes any state."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.orchestration.compile import ApprovalContext, ProposalRejectedError, compile_proposal
from src.orchestration.executor_assignment import ExecutorAssignment
from src.orchestration.gitlab_flow import acceptance_violations
from src.orchestration.repository_connection import RepositoryConnection
from src.orchestration.state import ActorKind
from tests.orchestration.test_compile import valid_proposal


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
