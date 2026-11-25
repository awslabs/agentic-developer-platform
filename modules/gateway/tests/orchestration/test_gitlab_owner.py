"""Persisted acceptance, native permissions and token cleanup for GitLab flows."""

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.orchestration import gitlab_owner as owner
from src.orchestration.execution_policy import Action, ExecutionPolicy, PolicyLimits, stamp_policy
from src.orchestration.gitlab_merge import GitlabMergeObserver
from src.orchestration.models import (
    OrchestrationAcceptedPlan,
    OrchestrationDecision,
    OrchestrationFlow,
    OrchestrationNode,
    OrchestrationPullRequestBinding,
)
from src.orchestration.policy_admission import AdmissionInputs
from src.orchestration.review_cycle import CycleBlockedError

INSTANCE, REPO, HEAD = "https://gitlab.example.test", "acme/product/service", "a" * 40


@pytest.fixture
async def authority(monkeypatch, db_session_factory):
    flow = OrchestrationFlow(
        id="flow", org_id="tenant", slug="flow", title="Flow", product_id="product", project_id="project", execution_paused=False
    )
    node = OrchestrationNode(
        id="node", org_id="tenant", flow_id="flow", epic_ref="epic", wave_ref="wave", node_ref="story", kind="story", title="Story", attempts=1
    )
    binding = OrchestrationPullRequestBinding(
        id="binding",
        org_id="tenant",
        flow_id="flow",
        node_id="node",
        attempt=1,
        provider="gitlab",
        provider_instance=INSTANCE,
        provider_repository_id=27,
        provider_pr_node_id="345",
        installation_id=None,
        repo=REPO,
        pr_number=9,
        head_sha=HEAD,
        revision=1,
        registered_by="worker",
        registered_by_kind="service",
    )
    policy = stamp_policy(
        ExecutionPolicy(
            org_id="tenant",
            repository_ids=[REPO],
            allowed_actions=[Action.REVIEW, Action.MERGE],
            expires_at=datetime.now(UTC) + timedelta(days=1),
            limits=PolicyLimits(max_spend_usd=10, max_wall_clock_seconds=3600, max_attempts_per_node=3, max_concurrent_actions=2),
        ),
        principal_id="human",
        org_id="tenant",
    )
    decision = OrchestrationDecision(
        id="acceptance", org_id="tenant", flow_id="flow", kind="plan_accepted", actor_id="human", actor_kind="human", actor_role="owner"
    )
    plan = OrchestrationAcceptedPlan(
        id="plan",
        org_id="tenant",
        flow_id="flow",
        version=2,
        plan_hash="f" * 64,
        accepted_by_decision_id="acceptance",
        plan_document={
            "product_id": "product",
            "project_id": "project",
            "execution_policy": policy.model_dump(mode="json"),
            "nodes": [
                {
                    "address": "flow/epic/wave/story",
                    "kind": "story",
                    "title": "Story",
                    "repository_identity": REPO,
                    "repository_connection": {"provider": "gitlab", "instance": INSTANCE, "project_id": 27},
                }
            ],
        },
    )
    async with db_session_factory() as db:
        db.add_all([flow, node, binding, decision, plan])
        await db.commit()
    monkeypatch.setattr(owner, "get_session_factory", lambda: db_session_factory)
    # Accounting and external identity/membership services are separate contracts.
    # Plan, node, binding and human decision resolution remain real database reads.
    inputs = AdmissionInputs(policy=policy, plan_version=2)
    monkeypatch.setattr(owner, "load_in_force_policy", AsyncMock(return_value=inputs))
    monkeypatch.setattr(owner, "resolve_root_user_entity_id", AsyncMock(side_effect=lambda db, org, value: value))
    monkeypatch.setattr(
        "src.admin.platform_authority.current_cognito_admin",
        Mock(side_effect=AssertionError("Product membership must not require global admin lookup")),
    )
    monkeypatch.setattr(owner, "resolve_project", AsyncMock())
    connection = SimpleNamespace(instance_url=INSTANCE, group_id=44, full_path="acme/product", subject="human", native_user_id=5)
    resolver = AsyncMock(return_value=connection)
    monkeypatch.setattr(owner, "resolve", resolver)
    registration = SimpleNamespace(
        source="gitlab", tenant_id="tenant", product_id="product", adp_project_id="project", instance=INSTANCE, project_id=27, repo=REPO
    )
    monkeypatch.setattr(owner, "root_bindings", lambda: [registration])
    oauth = AsyncMock(side_effect=AssertionError("Rejected authority must not issue a token"))
    monkeypatch.setattr(owner, "native_oauth", oauth)
    return SimpleNamespace(
        binding=binding,
        policy=policy,
        inputs=inputs,
        factory=db_session_factory,
        resolver=resolver,
        connection=connection,
        registration=registration,
        oauth=oauth,
    )


async def test_resolves_persisted_accepting_human(authority):
    connection, fence = await owner.owner_authority(authority.binding, merge=True)
    assert connection == authority.connection
    assert fence[:2] == (2, authority.policy.policy_hash)
    actor = authority.resolver.call_args.args[1]
    assert actor.user_id == "human" and actor.org_id == "tenant"
    assert actor.account_type == "human" and not actor.is_admin
    assert not actor.cognito_username


@pytest.mark.parametrize(
    "change",
    [
        "tenant",
        "head",
        "revision",
        "attempt",
        "provider",
        "native_project",
        "registration",
        "product",
        "paused",
        "expired",
        "principal",
        "human_gate",
        "repository",
        "revoked",
        "draft",
        "service_acceptance",
        "other_flow_acceptance",
    ],
)
async def test_invalid_authority_never_mints_owner_token(authority, change):
    binding = deepcopy(authority.binding)
    if change in {"tenant", "head", "revision", "attempt", "provider", "native_project"}:
        key, value = {
            "tenant": ("org_id", "other"),
            "head": ("head_sha", "b" * 40),
            "revision": ("revision", 2),
            "attempt": ("attempt", 2),
            "provider": ("provider", "github"),
            "native_project": ("provider_repository_id", 28),
        }[change]
        setattr(binding, key, value)
    elif change == "registration":
        authority.registration.tenant_id = "other"
    elif change in {"expired", "principal", "human_gate", "repository"}:
        key, value = {
            "expired": ("expires_at", datetime.now(UTC) - timedelta(seconds=1)),
            "principal": ("principal_id", "other"),
            "human_gate": ("human_gates", [Action.MERGE]),
            "repository": ("repository_ids", ["other/repo"]),
        }[change]
        setattr(authority.policy, key, value)
    elif change == "revoked":
        authority.resolver.return_value = None
    else:
        async with authority.factory() as db:
            if change in {"product", "paused"}:
                row = await db.get(OrchestrationFlow, "flow")
                setattr(row, "product_id" if change == "product" else "execution_paused", "other" if change == "product" else True)
            else:
                plan = await db.get(OrchestrationAcceptedPlan, "plan")
                plan.accepted_by_decision_id = None
                if change != "draft":
                    db.add(
                        OrchestrationDecision(
                            id="replacement",
                            org_id="tenant",
                            flow_id="other" if change == "other_flow_acceptance" else "flow",
                            kind="plan_accepted",
                            actor_id="human",
                            actor_kind="service" if change == "service_acceptance" else "human",
                            actor_role="owner",
                        )
                    )
                    plan.accepted_by_decision_id = "replacement"
            await db.commit()
    with pytest.raises(CycleBlockedError):
        async with owner.owner_client(binding, reauthorize=AsyncMock()):
            pytest.fail("Rejected authority received a token")
    authority.oauth.assert_not_called()


@pytest.mark.parametrize("operation", ["read", "merge", "revoked", "denied", "wrong_head", "other_write", "other_project"])
async def test_native_owner_is_scoped_rechecked_and_revoked(authority, monkeypatch, operation):
    requests, revoked = [], []
    project = dict(id=27, path_with_namespace=REPO, namespace={"id": 44, "kind": "group"}, auto_devops_enabled=False, ci_config_path=None)

    def respond(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer fixture-owner"
        assert "private-token" not in request.headers
        if request.url.path.endswith("/.gitlab-ci.yml"):
            return httpx.Response(404, json={})
        return httpx.Response(200, json=project)

    @asynccontextmanager
    async def oauth(connection):
        assert connection == authority.connection
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                yield client, {"Authorization": "Bearer fixture-owner"}
        finally:
            revoked.append(True)

    monkeypatch.setattr(owner, "native_oauth", oauth)
    bot = AsyncMock(side_effect=AssertionError("Owner operations must not mint or elevate bots"))
    monkeypatch.setattr("src.orchestration.gitlab_provider.project_credential", bot)
    callback = AsyncMock(side_effect=CycleBlockedError("revoked") if operation == "denied" else None)

    async def run():
        async with owner.owner_client(authority.binding, reauthorize=None if operation == "read" else callback) as api:
            assert api.credential == {}
            if operation == "read":
                assert not await GitlabMergeObserver(api).configured_ci(await api.get("/"), HEAD, "b" * 40)
                with pytest.raises(CycleBlockedError):
                    await api.request("PUT", "/merge_requests/9/merge", body={"sha": HEAD})
                return
            if operation == "revoked":
                authority.resolver.return_value = None
            path = (
                "/issues"
                if operation == "other_write"
                else "/../28/merge_requests/9/merge"
                if operation == "other_project"
                else "/merge_requests/9/merge"
            )
            await api.request("PUT", path, body={"sha": "b" * 40 if operation == "wrong_head" else HEAD})

    if operation in {"read", "merge"}:
        await run()
    else:
        with pytest.raises(CycleBlockedError):
            await run()
    assert revoked == [True]
    assert len([r for r in requests if r.method == "PUT"]) == (1 if operation == "merge" else 0)
    assert callback.await_count == (1 if operation in {"merge", "denied"} else 0)
    bot.assert_not_called()
