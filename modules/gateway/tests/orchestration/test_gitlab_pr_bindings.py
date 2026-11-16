"""Provider collisions and stale assignments at the shared MR registration seam."""
# ruff: noqa: F811 -- imported shared pytest fixtures

import json
from dataclasses import replace

import pytest

from src.orchestration.dispatch_pass import attempt_run_id
from src.orchestration.models import ActorKind, OrchestrationDecision, OrchestrationFlow, OrchestrationNode
from src.orchestration.pr_bindings import BindingError, PullRequestIdentity, binding_snapshot, register_binding, resolve_registration_target
from tests.orchestration.test_pr_bindings import engine, session  # noqa: F401

INSTANCE = "https://gitlab.example.test"


async def gitlab_story(session, *, issue=9, instance=INSTANCE, tamper=None):
    flow = OrchestrationFlow(org_id="org-a", slug=f"flow-{issue}", title="Deliver", state="running")
    session.add(flow)
    await session.flush()
    node = OrchestrationNode(
        org_id="org-a",
        flow_id=flow.id,
        epic_ref="epic",
        wave_ref="wave",
        node_ref=f"story-{issue}",
        kind="story",
        state="running",
        title="Implement",
        issue_ref=str(issue),
        attempts=1,
        repository_identity="acme/product/service",
        provider_repository_id=27,
        repository_connection={"provider": "gitlab", "instance": instance, "project_id": 27},
    )
    session.add(node)
    await session.flush()
    run_id = attempt_run_id(node.id, 1)
    assignment = dict(
        provider="gitlab",
        provider_instance=instance,
        provider_repository_id=27,
        installation_id=None,
        repo=node.repository_identity,
        issue=issue,
        flow_id=flow.id,
    )
    dispatch = dict(**assignment, assignment=dict(assignment), run_id=run_id, attempt=1, pr_binding_required=True)
    if tamper == "connection":
        node.repository_connection = {**node.repository_connection, "instance": "https://other.example.test"}
    elif tamper:
        (dispatch["assignment"] if tamper == "assignment" else dispatch)["provider_instance"] = "https://other.example.test"
    decision = OrchestrationDecision(
        org_id=node.org_id,
        flow_id=flow.id,
        node_id=node.id,
        kind="node_dispatched",
        actor_id="engine",
        actor_role="engine",
        actor_kind="service",
        reason=json.dumps(dispatch),
    )
    session.add(decision)
    await session.flush()
    return node, run_id, decision


def mr(target):
    return PullRequestIdentity(target.provider_repository_id, "42", target.repo, 5, "a" * 40, "gitlab", target.provider_instance)


async def test_gitlab_registration_retries_keep_the_same_bound_artifact(session):
    node, run_id, _ = await gitlab_story(session)
    target = await resolve_registration_target(session, run_id=run_id)
    assert target.installation_id is None and target.provider_instance == INSTANCE
    row, created = await register_binding(session, target=target, pr=mr(target), actor_id="worker", actor_kind=ActorKind.SERVICE)
    retry, again = await register_binding(session, target=target, pr=mr(target), actor_id="worker", actor_kind=ActorKind.SERVICE)
    assert created and not again and row.id == retry.id
    assert binding_snapshot(row)["provider"] == "gitlab"
    assert row.node_id == node.id
    from src.orchestration.pr_bindings import binding_summary

    summary = binding_summary(row)
    assert summary["url"] == INSTANCE + "/acme/product/service/-/merge_requests/5"
    assert summary["provider"] == "gitlab" and summary["provider_instance"] == INSTANCE


async def test_same_numeric_mr_on_another_instance_is_distinct(session):
    rows = []
    for issue, instance in [(9, INSTANCE), (10, "https://other.example.test")]:
        _, run, _ = await gitlab_story(session, issue=issue, instance=instance)
        target = await resolve_registration_target(session, run_id=run)
        row, _ = await register_binding(session, target=target, pr=mr(target), actor_id="worker", actor_kind=ActorKind.SERVICE)
        rows.append(row)
    assert rows[0].id != rows[1].id


@pytest.mark.parametrize("field,value", [("provider", "github"), ("provider_instance", "https://other.example.test"), ("provider_repository_id", 44)])
async def test_provider_identity_cannot_cross_the_accepted_scope(session, field, value):
    _, run, _ = await gitlab_story(session)
    target = await resolve_registration_target(session, run_id=run)
    with pytest.raises(BindingError):
        await register_binding(session, target=target, pr=replace(mr(target), **{field: value}), actor_id="worker", actor_kind=ActorKind.SERVICE)


@pytest.mark.parametrize("part", ["assignment", "dispatch", "connection"])
async def test_modified_dispatch_or_connection_cannot_register(session, part):
    _, run, _ = await gitlab_story(session, tamper=part)
    with pytest.raises(BindingError):
        await resolve_registration_target(session, run_id=run)


async def test_completion_reads_only_the_owned_gitlab_mr(session):
    from unittest.mock import AsyncMock

    from src.orchestration.results import _story_evidence

    node, run_id, _ = await gitlab_story(session)
    target = await resolve_registration_target(session, run_id=run_id)
    row, _ = await register_binding(session, target=target, pr=mr(target), actor_id="worker", actor_kind=ActorKind.SERVICE)
    source = AsyncMock()
    source.bound_pull_request.return_value = None
    url, hold = await _story_evidence(session, node=node, dispatch={"pr_binding_required": True}, source=source, installation_id=None)
    assert url is None and hold
    source.merged_story.assert_not_called()
    assert source.bound_pull_request.call_args.kwargs["binding"] is row
    assert source.bound_pull_request.call_args.kwargs["installation_id"] is None


async def test_gitlab_never_infers_delivery_from_issue_closure(session):
    from unittest.mock import AsyncMock

    from src.orchestration.results import _story_evidence

    node, _, _ = await gitlab_story(session)
    source = AsyncMock()
    url, hold = await _story_evidence(session, node=node, dispatch={}, source=source, installation_id=None)
    assert url is None and hold
    source.merged_story.assert_not_called()
    source.bound_pull_request.assert_not_called()
