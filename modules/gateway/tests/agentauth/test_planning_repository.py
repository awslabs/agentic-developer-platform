"""Planning-only origin -> real coordinator enrollment -> two repository workers."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from src.orchestration.models import OrchestrationAcceptedPlan, OrchestrationEdge, OrchestrationFlow, OrchestrationNode
from tests.agentauth.test_graph_dispatch import accept_launch
from tests.agentauth.test_wave_dispatch import (  # noqa: F401
    bind,
    bootstrap_child,
    child_dispatch,
    engine,
    enroll,
    messages,
    session,
    session_factory,
    start_wave,
    store,
)
from tests.agentauth.test_wave_dispatch import graph_context as graph_context_fixture
from tests.orchestration.test_dispatch_pass import _make_flow, _make_node

graph_context = graph_context_fixture


@pytest.fixture
async def planning_context(graph_context, monkeypatch):
    ctx = graph_context
    async with ctx.session_factory() as sql:
        first = await sql.get(OrchestrationNode, ctx.node.id)
        second = await _make_node(sql, ctx.flow, node_ref="backend", issue_ref="43")
        for node, name, identity in ((first, "org/frontend", 1001), (second, "org/backend", 1002)):
            node.epic_ref, node.wave_ref = "epic-4191", "wave-1"
            node.repository_identity = name
            node.provider_repository_id = identity
            node.repository_connection = {"provider": "github", "installation_id": 123}
        evaluation = await _make_node(sql, ctx.flow, node_ref="eval", kind="eval", issue_ref=None, state="pending")
        evaluation.epic_ref, evaluation.wave_ref = "epic-4191", "wave-1"
        sql.add(OrchestrationEdge(org_id="tenant", flow_id=ctx.flow.id, from_node_id=first.id, to_node_id=second.id))
        await sql.commit()
        ctx.second_id, ctx.evaluation_id = second.id, evaluation.id
    await accept_launch(ctx)
    async with ctx.session_factory() as sql:
        plan = await sql.scalar(select(OrchestrationAcceptedPlan).where(OrchestrationAcceptedPlan.flow_id == ctx.flow.id))
        plan.plan_document = {
            **plan.plan_document,
            "nodes": [
                *plan.plan_document["nodes"],
                {
                    "address": f"{ctx.flow.slug}/epic-4191/wave-1/backend",
                    "kind": "story",
                    "title": "Backend change",
                    "issue_ref": "43",
                    "repository_identity": "org/backend",
                    "provider_repository_id": 1002,
                    "repository_connection": {"provider": "github", "installation_id": 123},
                },
            ],
        }
        await sql.commit()
    ctx.binding = {"repo": "org/repo", "epic_ref": "epic-4191", "wave_ref": "wave-1", "orchestrator_issue": 44, "evaluation_issue": 45}
    ctx.verify_issues = AsyncMock(return_value=987)
    monkeypatch.setattr("src.agentauth.waves.verify_materialized_issues", ctx.verify_issues)
    return ctx


async def test_planning_origin_enrolls_and_dispatches_two_repositories(planning_context):
    ctx = planning_context
    await enroll(ctx)
    root = ctx.store._read("TENANT#tenant", f"GRANT#{ctx.child.invocation}#1")
    assert set(root["repo_scope"]["SS"]) == {"org/repo", "org/frontend", "org/backend"}
    launch, headers = await start_wave(ctx)
    assert (await bind(ctx)).status_code == 200  # Materialization retry keeps the same mapping.
    invocation = launch.json()["invocation_id"]
    coordinator = ctx.store._read("TENANT#tenant", f"GRANT#{invocation}#1")
    assert set(coordinator["repo_scope"]["SS"]) == set(root["repo_scope"]["SS"])

    async def request(repo, request_id):
        return await ctx.client.post(
            "/internal/v1/agent/dispatch",
            headers=headers,
            json={
                "persona": "developer",
                "target": {"repo": repo, "issue": 43},
                "request_id": request_id,
            },
        )

    # A shared issue number must never route to another repository, and the
    # coordinator's broader scope cannot bypass graph dependencies.
    assert (await request("org/unrelated", "outside")).status_code == 404
    assert (await request("org/backend", "blocked")).status_code == 404
    for repo, identity, node_id in (("org/frontend", 1001, ctx.node.id), ("org/backend", 1002, ctx.second_id)):
        response = await request(repo, str(identity))
        assert response.status_code == 202, response.text
        assert (await request(repo, str(identity))).json() == response.json()
        child_id = response.json()["invocation_id"]
        execution = ctx.store._read("TENANT#tenant", f"EXEC#{child_id}")
        assert execution["repo"] == {"S": repo}
        assert execution["provider_repository_id"] == {"N": str(identity)}
        child_grant = ctx.store._read("TENANT#tenant", f"GRANT#{child_id}#1")
        assert child_grant["repo_scope"]["SS"] == [repo]
        boot, _ = await bootstrap_child(ctx, child_id)
        assert boot.status_code == 200, boot.text
        # Model the engine consuming a successful result before the successor.
        async with ctx.session_factory() as sql:
            await sql.execute(update(OrchestrationNode).where(OrchestrationNode.id == node_id).values(state="passed"))
            await sql.commit()
        ctx.store.authority.release_dispatch(
            grant_id=execution["parent_grant_id"]["S"], tenant_id="tenant", reservation_id=execution["dispatch_reservation_id"]["S"]
        )

    async with ctx.session_factory() as sql:
        await sql.execute(update(OrchestrationNode).where(OrchestrationNode.id == ctx.evaluation_id).values(state="ready"))
        await sql.commit()
    evaluation = await ctx.client.post(
        "/internal/v1/agent/dispatch",
        headers=headers,
        json={"persona": "operations", "target": {"repo": "org/repo", "issue": 45}, "request_id": "evaluate"},
    )
    assert evaluation.status_code == 202, evaluation.text
    evaluation_id = evaluation.json()["invocation_id"]
    assert ctx.store._read("TENANT#tenant", f"EXEC#{evaluation_id}")["provider_repository_id"] == {"N": "987"}
    assert (await bootstrap_child(ctx, evaluation_id))[0].status_code == 200
    assert len(messages(ctx)) == 4  # Coordinator, two distinct story workers, evaluation.


async def test_coordinator_refuses_repository_drift_before_enrollment(planning_context):
    ctx = planning_context
    async with ctx.session_factory() as sql:
        await sql.execute(update(OrchestrationNode).where(OrchestrationNode.id == ctx.second_id).values(provider_repository_id=9999))
        await sql.commit()
    response = await ctx.client.post("/internal/v1/agent/bootstrap", json=ctx.bootstrap, headers=ctx.headers)
    assert response.status_code == 404
    grant = ctx.store._read("TENANT#tenant", f"GRANT#{ctx.child.invocation}#1")
    assert grant["repo_scope"]["SS"] == ["org/repo"]


@pytest.mark.parametrize("change", ["origin", "unbound_story", "provider_identity"])
async def test_planning_wave_requires_verified_accepted_binding(planning_context, change):
    ctx = planning_context
    await enroll(ctx)
    async with ctx.session_factory() as sql:
        if change == "origin":
            flow = await sql.get(OrchestrationFlow, ctx.flow.id)
            flow.origin_ref = {**flow.origin_ref, "repository_id": 9999}
        elif change == "unbound_story":
            await sql.execute(update(OrchestrationNode).where(OrchestrationNode.id == ctx.second_id).values(repository_connection=None))
        else:
            ctx.verify_issues.return_value = 9999
        await sql.commit()
    assert (await bind(ctx)).status_code == 404


@pytest.mark.parametrize("repository", ["org/unrelated", "org/repo", None])
async def test_wave_intent_collision_is_repository_qualified(planning_context, repository):
    ctx = planning_context
    await enroll(ctx)
    async with ctx.session_factory() as sql:
        other = await _make_flow(sql, org_id="tenant", slug="other-intent")
        other.intent_ref = "44"
        other.origin_ref = (
            {**ctx.flow.origin_ref, "repository": repository, "repository_id": 987 if repository == "org/repo" else 9999, "issue_number": 44}
            if repository
            else None
        )
        await sql.commit()
    response = await bind(ctx)
    assert response.status_code == (200 if repository == "org/unrelated" else 404), response.text
