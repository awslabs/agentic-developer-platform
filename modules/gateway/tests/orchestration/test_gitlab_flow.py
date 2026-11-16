"""Engine launches must retain Product identity and live flow authority."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.gitlab_execution import validate_execution
from src.agentauth.root_bindings import RootBinding
from src.orchestration import accepted_node, gitlab_flow
from src.orchestration.repository_connection import RepositoryConnection
from src.orchestration.run_store import EngineRunStore


@pytest.fixture
def flow(monkeypatch):
    connection = RepositoryConnection(provider="gitlab", instance="https://gitlab.example.test", project_id=27)
    registration = RootBinding(
        source="gitlab",
        producer_role="arn:aws:iam::123456789012:role/webhook",
        tenant_id="tenant-a",
        instance=connection.instance,
        project_id=27,
        repo="acme/product/service",
        product_id="product-a",
        adp_project_id="project-a",
        credential_secret_arn="fixture-secret",
        agent_user_id=42,
        personas={"agent-codex-developer", "agent-codex-reviewer"},
    )
    relation = SimpleNamespace(project_id="project-a", relationship_revision=3)
    monkeypatch.setattr(gitlab_flow, "resolve_registration", AsyncMock(return_value=registration))
    monkeypatch.setattr(
        gitlab_flow, "resolve_project", AsyncMock(return_value=(SimpleNamespace(id="product-a"), relation, SimpleNamespace(members={"sso-user": 81})))
    )
    monkeypatch.setattr(gitlab_flow, "desired_members", AsyncMock(return_value={"sso-user": {"access_level": 30, "subject": "human-sub"}}))
    monkeypatch.setattr(gitlab_flow, "tenant_member_principal", AsyncMock(return_value=SimpleNamespace(id="human-a")))
    monkeypatch.setattr(gitlab_flow, "resolve_product", AsyncMock())
    session = SimpleNamespace(get=AsyncMock(return_value=None), add=Mock())
    node = SimpleNamespace(
        org_id="tenant-a",
        id="node-a",
        flow_id="flow-a",
        attempts=1,
        repository_connection=connection.model_dump(mode="json"),
        repository_identity=registration.repo,
        provider_repository_id=27,
        issue_ref="#9",
    )
    contract = SimpleNamespace(node=SimpleNamespace(repository_connection=connection), product_id="product-a", project_id="project-a")
    envelope = {
        "message_id": "run-a",
        "tenant_id": "tenant-a",
        "persona": "agent-codex-developer",
        "source_ref": {"provider": "gitlab", "instance": connection.instance, "provider_repository_id": 27, "repo": registration.repo, "issue": 9},
        "channel": "orchestration",
        "arrived_at": "2026-01-01T00:00:00Z",
        "actor": {"user_id": "human-a"},
        "correlation": {"correlation_id": "run-a", "root_human_id": "human-a"},
        "orchestration": {"node_id": "node-a", "flow_id": "flow-a", "attempt": 1, "graph_address": "flow/epic/wave/story"},
    }
    return SimpleNamespace(session=session, node=node, contract=contract, envelope=envelope, connection=connection)


async def prepare(flow, **updates):
    return await gitlab_flow.prepare_context(
        flow.session,
        node=flow.node,
        contract=flow.contract,
        user_id=updates.get("user_id", "human-a"),
        authority_human_id="human-sub",
        envelope=flow.envelope,
    )


@pytest.mark.asyncio
async def test_flow_attribution_is_reserved_before_worker_publication(flow):
    context = await prepare(flow)
    row = flow.session.add.call_args.args[0]
    assert (row.tenant_id, row.run_id, row.product_id, row.project_id, row.owner_user_id) == (
        "tenant-a",
        "run-a",
        "product-a",
        "project-a",
        "human-a",
    )
    assert (context["flow_id"], context["node_id"], context["node_attempt"], context["authority_human_id"]) == ("flow-a", "node-a", 1, "human-sub")
    assert flow.envelope["channel"] == "orchestration"
    assert flow.envelope["product_id"] == "product-a"
    event = EngineRunStore.build_item(flow.envelope)
    assert event["source_url"] == "https://gitlab.example.test/acme/product/service/-/issues/9"
    assert event["provider"] == "gitlab" and event["product_id"] == "product-a"
    assert "installation_id" not in event
    assert event["engine_node_id"] == "node-a"


@pytest.mark.asyncio
async def test_dispatched_run_matches_the_model_budget_project_binding(flow, monkeypatch):
    from src.budget.run_binding import RunBinding
    from src.products import work_scope

    await prepare(flow)
    row = flow.session.add.call_args.args[0]
    flow.session.get.return_value = row
    monkeypatch.setattr(work_scope, "authorize_project_selection", AsyncMock())
    binding = RunBinding(
        run_id="run-a",
        correlation_id="flow-a",
        tenant_id="tenant-a",
        user_id="human-a",
        root_human_id="human-a",
        is_human_rooted=True,
        flow_id="flow-a",
    )
    # Exercise the actual budget attribution reader, which rejects missing or
    # different flow IDs even when the Product and Project match.
    result = await work_scope.resolve_run_project(flow.session, binding=binding)
    assert (result.flow_id, result.product_id, result.project_id) == ("flow-a", "product-a", "project-a")
    flow.session.add.reset_mock()
    await prepare(flow)
    flow.session.add.assert_not_called()
    for changed in (None, "another-flow"):
        row.flow_id = changed
        with pytest.raises(work_scope.ProjectScopeError, match="does not match its authority"):
            await work_scope.resolve_run_project(flow.session, binding=binding)
        with pytest.raises(BootstrapRefusedError, match="attribution conflict"):
            await prepare(flow)


@pytest.mark.asyncio
async def test_nonmember_approver_cannot_create_product_run(flow):
    with pytest.raises(BootstrapRefusedError, match="current GitLab Product membership"):
        await prepare(flow, user_id="human-other")
    flow.session.add.assert_not_called()
    assert "gitlab_binding" not in flow.envelope


@pytest.mark.asyncio
async def test_conflicting_existing_attribution_is_not_reassigned(flow):
    flow.session.get.return_value = SimpleNamespace(product_id="product-other")
    with pytest.raises(BootstrapRefusedError, match="attribution conflict"):
        await prepare(flow)
    flow.session.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [None, "product", "instance", "project", "issue", "repository"])
async def test_flow_binding_matches_the_accepted_product_and_repository(flow, monkeypatch, mutation):
    context = await prepare(flow)
    monkeypatch.setattr(gitlab_flow, "validate_product_execution", AsyncMock(return_value=context))
    monkeypatch.setattr(accepted_node, "accepted_node_contract", AsyncMock(return_value=flow.contract))
    execution = {"provider": {"S": "gitlab"}, "provider_instance": {"S": flow.connection.instance}}
    if mutation == "product":
        flow.contract.product_id = "product-other"
    elif mutation == "instance":
        execution["provider_instance"] = {"S": "https://other.example.test"}
    elif mutation == "project":
        flow.contract.project_id = "project-other"
    elif mutation == "issue":
        flow.node.issue_ref = "#10"
    elif mutation == "repository":
        flow.node.provider_repository_id = 28
    if mutation:
        with pytest.raises(BootstrapRefusedError, match="assignment changed"):
            await gitlab_flow.validate_flow_binding(flow.session, node=flow.node, execution=execution, grant=object())
    else:
        assert await gitlab_flow.validate_flow_binding(flow.session, node=flow.node, execution=execution, grant=object()) == context


@pytest.mark.asyncio
async def test_gitlab_session_cannot_bypass_revoked_engine_approval(monkeypatch):
    from src.agentauth import engine, gitlab_execution

    verify = AsyncMock(side_effect=BootstrapRefusedError("engine flow is no longer authorized"))
    product = AsyncMock()
    monkeypatch.setattr(engine, "validate_engine_authority", verify)
    monkeypatch.setattr(gitlab_execution, "validate_product_execution", product)
    grant = SimpleNamespace(authority=SimpleNamespace(kind="gate_decision"))
    with pytest.raises(BootstrapRefusedError, match="no longer authorized"):
        await validate_execution(object(), {"gitlab_binding": {"S": "{}"}}, grant)
    verify.assert_awaited_once()
    product.assert_not_awaited()
