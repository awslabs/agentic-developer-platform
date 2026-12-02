# ruff: noqa: F811
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.agentauth import task_tool_routes as routes
from src.agentauth.task_repository_policy import freeze_repository
from src.products.configuration import ProjectConfiguration
from src.products.delivery_profile import DeliveryPipeline
from src.tasks.records import payload_digest, task_ops_partition
from src.tasks.store import _protected_grant_digest
from tests.agentauth.test_task_release_settings import PIPELINE, RELEASE_CONTRACT, RESOURCE_ID, settings
from tests.agentauth.test_task_tool_authorization import authority  # noqa: F401


def release_authority(authority):
    selected = settings()
    for reference in [selected["environment"], selected["pipeline"], *selected["components"], *selected["sources"], *selected["critical_suites"]]:
        reference["tenant_id"] = "tenant"
        reference["project_id"] = "project"
    source = selected["sources"][0]["record_revision"]
    binding = {
        "provider": "github",
        "connection_id": "installation:42",
        "repository_id": "123",
        "repository": "example/release",
        "base_branch": "main",
        "source_revision": source,
        "path_prefixes": ["src"],
    }
    repository = freeze_repository({"repository_binding": "app"}, {"repositories": {"app": binding}})
    frozen = {
        "configuration_revision": 3,
        "configuration": ProjectConfiguration.model_validate({"release_agent": selected}).release_agent.model_dump(mode="json"),
        "pipeline": DeliveryPipeline.model_validate(PIPELINE).model_dump(mode="json"),
        "repository_resource_id": RESOURCE_ID,
    }
    authority.task.update(
        persona="agent-task-gpt-developer", tool_grants=["release.inspect"], input_payload={"inputs": {"release": {"configuration_revision": 3}}}
    )
    authority.grant.update(
        tool_grants=["release.inspect"],
        repository_binding=repository,
        input={"release_settings": frozen, "work_scope": {"tenant_id": "tenant", "project_id": "project"}},
    )
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    authority.policy.update(allowed_personas=["agent-task-gpt-developer"], allowed_tools=["release.inspect"], repositories={"app": binding})
    authority.repo.authority_table_name = "authority"
    authority.repo._client = object()
    authority.repo._get = Mock(return_value=None)
    authority.env = {"ADP_TASK_PERSONA_TOOLS": '{"agent-task-gpt-developer":["release.inspect"]}'}
    return frozen, repository


def test_inspection_permission_requires_live_policy_and_release_input(authority):
    release_authority(authority)
    assert routes.authorize_tool(authority.repo, authority.policies, authority.identity, "release.inspect", env=authority.env)["task"]["task_id"]
    authority.task["input_payload"] = {"inputs": {}}
    with pytest.raises(HTTPException, match="Release Task scope unavailable"):
        routes.authorize_tool(authority.repo, authority.policies, authority.identity, "release.inspect", env=authority.env)
    authority.task["input_payload"] = {"inputs": {"release": {"configuration_revision": 3}}}
    authority.policy["status"] = "revoked"
    with pytest.raises(HTTPException, match="Task tool policy refused"):
        routes.authorize_tool(authority.repo, authority.policies, authority.identity, "release.inspect", env=authority.env)


def test_release_repair_tools_require_frozen_permission_and_retained_failure(authority):
    frozen, _ = release_authority(authority)
    tools = ["release.inspect", "repository.read", "repository.write", "repository.commit", "validation.run", "change.create"]
    authority.task["tool_grants"] = tools
    authority.grant["tool_grants"] = tools
    authority.policy["allowed_tools"] = tools
    authority.env["ADP_TASK_PERSONA_TOOLS"] = json.dumps({"agent-task-gpt-developer": tools})
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    source = frozen["configuration"]["sources"][0]["record_revision"]
    authority.repo._get = Mock(return_value=None)
    assert routes.authorize_tool(authority.repo, authority.policies, authority.identity, "repository.read", env=authority.env)
    for tool in tools[2:]:
        with pytest.raises(HTTPException, match="Release failure diagnostics are not retained"):
            routes.authorize_tool(authority.repo, authority.policies, authority.identity, tool, env=authority.env)
    authority.repo._get.return_value = {
        "binding": {
            "task_id": authority.identity.task_id,
            "invocation_id": authority.identity.invocation_id,
            "grant_digest": authority.task["grant_digest"],
            "source_revision": source,
        }
    }
    with pytest.raises(HTTPException, match="critical suites are not enrolled"):
        routes.authorize_tool(authority.repo, authority.policies, authority.identity, "change.create", env=authority.env)
    check = {"name": "integration", "image": "sha256:" + "a" * 64, "argv": ["/opt/adp-checks/integration"]}
    authority.policy["repositories"]["app"]["validation_checks"] = [check]
    authority.grant["repository_binding"] = freeze_repository({"repository_binding": "app"}, authority.policy)
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    authority.repo._get.return_value["binding"]["grant_digest"] = authority.task["grant_digest"]
    for tool in tools[2:]:
        assert routes.authorize_tool(authority.repo, authority.policies, authority.identity, tool, env=authority.env)
    frozen["configuration"]["allow_repair"] = False
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    with pytest.raises(HTTPException, match="Release repair is not authorized"):
        routes.authorize_tool(authority.repo, authority.policies, authority.identity, "change.create", env=authority.env)
    frozen["configuration"]["allow_repair"] = True
    frozen["configuration"]["max_repair_attempts"] = 0
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    for tool in tools[2:]:
        with pytest.raises(HTTPException, match="Release repair is not authorized"):
            routes.authorize_tool(authority.repo, authority.policies, authority.identity, tool, env=authority.env)
    frozen["configuration"]["max_repair_attempts"] = 2
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    authority.task["state"] = "cancel_requested"
    with pytest.raises(HTTPException, match="Task no longer authorizes tools"):
        routes.authorize_tool(authority.repo, authority.policies, authority.identity, "change.create", env=authority.env)


def test_release_inspection_route_rejects_child_selected_workflow_and_uses_frozen_grant(authority, monkeypatch):
    frozen, repository = release_authority(authority)
    db = SimpleNamespace(expire_all=lambda: None)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: db
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    inspected = []
    retained = []

    def retain(repo, identity, task, frozen, result):
        retained.append((repo, identity, task, frozen, result))

    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_workflow_evidence", retain)

    async def provider(**kwargs):
        await kwargs["reauthorize"]()
        inspected.append(kwargs)
        return {"workflow_path": ".github/workflows/release.yml", "source_revision": "a" * 40}

    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_github_release", provider)
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    body = {"schema_version": "1.0", "attempt": attempt, "operation_id": "inspect-one", "operation": "inspect", "payload": {}}
    with TestClient(app) as client:
        assert client.post("/internal/v1/agent/task/release-inspect", json=body | {"workflow": "another.yml"}).status_code == 422
        receipt = client.post("/internal/v1/agent/task/release-inspect", json=body)
        assert receipt.status_code == 200, receipt.text
        assert inspected[0]["release"] == frozen and inspected[0]["repository"] == repository
        assert receipt.json()["result"]["source_revision"] == "a" * 40
        assert retained[0][0] is authority.repo and retained[0][3] == frozen
        assert retained[0][4] == receipt.json()["result"]
        authority.grant["input"]["release_settings"]["configuration_revision"] = 4
        authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
        assert client.post("/internal/v1/agent/task/release-inspect", json=body).status_code == 403


def test_release_inspection_binds_a_live_target_without_claiming_deployment_success(authority, monkeypatch):
    frozen, _ = release_authority(authority)
    frozen["pipeline"] = DeliveryPipeline.model_validate(PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}).model_dump(
        mode="json"
    )
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    db = SimpleNamespace(expire_all=lambda: None)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: db
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    inspected = AsyncMock(return_value={"source_revision": "a" * 40})
    resolved = AsyncMock(
        return_value=SimpleNamespace(
            canonical_key="v1:" + "f" * 64,
            evidence=SimpleNamespace(verified_at="2026-11-30T00:00:00Z"),
            account_id="000000000000",
            region="us-east-1",
            resource_kind=RELEASE_CONTRACT["resource_kind"],
            resource_id=RELEASE_CONTRACT["resource_id"],
        )
    )
    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_github_release", inspected)
    monkeypatch.setattr("src.agentauth.task_release_target.resolve_release_target", resolved)
    reconciled = Mock(return_value={"status": "unknown", "automatic_replay_permitted": False})
    monkeypatch.setattr("src.agentauth.task_release_dispatch.reconcile_release_dispatch", reconciled)
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    body = {"schema_version": "1.0", "attempt": attempt, "operation_id": "inspect-target", "operation": "inspect", "payload": {}}
    with TestClient(app) as client:
        response = client.post("/internal/v1/agent/task/release-inspect", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["dispatch_reconciliation"] == {"status": "unknown", "automatic_replay_permitted": False}
    reconciled.assert_called_once()
    assert response.json()["result"]["physical_identity"] == {
        "status": "verified",
        "target_key": "v1:" + "f" * 64,
        "verified_at": "2026-11-30T00:00:00Z",
        "account_id": "000000000000",
        "region": "us-east-1",
        "resource_kind": RELEASE_CONTRACT["resource_kind"],
        "resource_id": RELEASE_CONTRACT["resource_id"],
    }
    resolved.assert_awaited_once_with(db, identity=authority.identity, frozen=frozen, scope=authority.grant["input"]["work_scope"])


@pytest.mark.parametrize("max_repair_attempts", [0, 2])
def test_failed_release_inspection_retains_diagnostics_before_repair(authority, monkeypatch, max_repair_attempts):
    frozen, _ = release_authority(authority)
    frozen["configuration"]["max_repair_attempts"] = max_repair_attempts
    frozen["pipeline"] = DeliveryPipeline.model_validate(PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}).model_dump(
        mode="json"
    )
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    db = SimpleNamespace(expire_all=lambda: None)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: db
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    failure = {
        "source_revision": frozen["configuration"]["sources"][0]["record_revision"],
        "observed_run": {
            "run_id": 456,
            "status": "completed",
            "conclusion": "failure",
            "diagnostics": {"status": "observed", "excerpt": "##[error] failure", "truncated": False},
        },
    }
    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_github_release", AsyncMock(return_value=failure))
    physical = SimpleNamespace(
        canonical_key="v1:" + "f" * 64,
        evidence=SimpleNamespace(verified_at="2026-11-30T00:00:00Z"),
        account_id="000000000000",
        region="us-east-1",
        resource_kind=RELEASE_CONTRACT["resource_kind"],
        resource_id=RELEASE_CONTRACT["resource_id"],
    )
    monkeypatch.setattr("src.agentauth.task_release_target.resolve_release_target", AsyncMock(return_value=physical))
    retained = Mock()
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_failure_evidence", retained)
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_workflow_evidence", Mock(return_value=None))
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/agent/task/release-inspect",
            json={
                "schema_version": "1.0",
                "attempt": attempt,
                "operation_id": "inspect-failure",
                "operation": "inspect",
                "payload": {},
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["observed_run"]["diagnostics"]["excerpt"] == "##[error] failure"
    retained.assert_called_once()
    assert retained.call_args.args[:4] == (authority.repo, authority.identity, authority.task, frozen)
    assert retained.call_args.args[4]["physical_identity"]["target_key"] == physical.canonical_key
    if max_repair_attempts == 0:
        authority.repo._get.assert_called_with(
            task_ops_partition(authority.task["task_id"]), "RELEASE#DISPATCH#" + frozen["configuration"]["sources"][0]["record_revision"]
        )


def test_release_inspection_binds_workflow_checks_to_observed_target(authority, monkeypatch):
    frozen, _ = release_authority(authority)
    frozen["pipeline"] = DeliveryPipeline.model_validate(PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}).model_dump(
        mode="json"
    )
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    db = SimpleNamespace(expire_all=lambda: None)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: db
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    source = frozen["configuration"]["sources"][0]["record_revision"]
    report = {
        "status": "workflow_verified",
        "account_id": "000000000000",
        "region": "us-east-1",
        "target_resource_kind": RELEASE_CONTRACT["resource_kind"],
        "target_resource_id": RELEASE_CONTRACT["resource_id"],
        "actual_revision": source,
    }
    provider = AsyncMock(
        return_value={
            "source_revision": source,
            "observed_run": {
                "revision_evidence": {"status": "verified"},
                "critical_suite_reports": [{"suite_id": "integration", "status": "verified"}],
                "delivery_evidence": report,
            },
        }
    )
    physical = SimpleNamespace(
        canonical_key="v1:" + "f" * 64,
        evidence=SimpleNamespace(verified_at="2026-11-30T00:00:00Z"),
        account_id="000000000000",
        region="us-east-1",
        resource_kind=RELEASE_CONTRACT["resource_kind"],
        resource_id=RELEASE_CONTRACT["resource_id"],
    )
    retained = Mock()
    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_github_release", provider)
    monkeypatch.setattr("src.agentauth.task_release_target.resolve_release_target", AsyncMock(return_value=physical))
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_workflow_evidence", retained)
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    body = {"schema_version": "1.0", "attempt": attempt, "operation_id": "inspect-target", "operation": "inspect", "payload": {}}
    with TestClient(app) as client:
        response = client.post("/internal/v1/agent/task/release-inspect", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["result"]["observed_run"]["target_binding"] == "verified"
        assert response.json()["result"]["observed_run"]["verification"] == "verified"
        assert retained.call_args.args[-1] == response.json()["result"]
        provider.return_value = {"source_revision": source, "observed_run": {"delivery_evidence": report | {"region": "other"}}}
        refused = client.post("/internal/v1/agent/task/release-inspect", json=body)
        assert refused.status_code == 409
        assert retained.call_count == 1


def test_release_dispatch_is_leased_journaled_and_not_replayed(authority, monkeypatch):
    from src.orchestration.environment_leases import LeaseOutcomeKind

    frozen, repository = release_authority(authority)
    frozen["pipeline"] = DeliveryPipeline.model_validate(PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}).model_dump(
        mode="json"
    )
    grants = ["release.inspect", "release.dispatch"]
    authority.task["tool_grants"] = grants
    authority.grant["tool_grants"] = grants
    authority.policy["allowed_tools"] = grants
    authority.env["ADP_TASK_PERSONA_TOOLS"] = '{"agent-task-gpt-developer":["release.inspect","release.dispatch"]}'
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    db = SimpleNamespace(
        expire_all=lambda: None,
        commit=AsyncMock(),
        rollback=AsyncMock(),
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)),
    )
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: db
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    preflight = {
        "provider": "github",
        "repository_id": "123",
        "source_revision": "a" * 40,
        "workflow_path": ".github/workflows/release.yml",
        "workflow_blob": "b" * 40,
        "dispatch_ref": "main",
        "dispatch_revision": "c" * 40,
    }
    inspected = AsyncMock(return_value=preflight)
    physical = SimpleNamespace(canonical_key="v1:" + "f" * 64, evidence=SimpleNamespace(verified_at="2026-11-30T00:00:00Z"))
    lease = SimpleNamespace(canonical_target_key=physical.canonical_key)
    acquired = AsyncMock(return_value=SimpleNamespace(kind=LeaseOutcomeKind.APPLIED, lease=lease))
    reserve = Mock(side_effect=[(object(), True), (object(), False)])
    dispatched = AsyncMock()
    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_github_release", inspected)
    monkeypatch.setattr("src.agentauth.task_release_provider.dispatch_github_release", dispatched)
    monkeypatch.setattr("src.agentauth.task_release_target.resolve_release_target", AsyncMock(return_value=physical))
    monkeypatch.setattr("src.orchestration.environment_leases.acquire_lease", acquired)
    monkeypatch.setattr("src.agentauth.task_release_dispatch.reserve_release_dispatch", reserve)
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    body = {"schema_version": "1.0", "attempt": attempt, "operation_id": "one", "operation": "dispatch", "payload": {}}
    with TestClient(app) as client:
        assert client.post("/internal/v1/agent/task/release-dispatch", json=body | {"workflow": "other"}).status_code == 422
        authority.policy["allowed_tools"] = ["release.inspect"]
        assert client.post("/internal/v1/agent/task/release-dispatch", json=body).status_code == 403
        authority.policy["allowed_tools"] = grants
        first = client.post("/internal/v1/agent/task/release-dispatch", json=body)
        second = client.post("/internal/v1/agent/task/release-dispatch", json=body)
        acquired.return_value = SimpleNamespace(kind=LeaseOutcomeKind.CONFLICT, lease=None)
        assert client.post("/internal/v1/agent/task/release-dispatch", json=body).status_code == 409
        inspected.return_value = {**preflight, "observed_run": {"status": "queued", "run_id": 456}}
        waiting = client.post("/internal/v1/agent/task/release-dispatch", json=body)
        inspected.return_value = preflight
        authority.task["state"] = "cancel_requested"
        cancelled = client.post("/internal/v1/agent/task/release-dispatch", json=body)
        authority.task["state"] = "running"
        authority.policy["status"] = "revoked"
        revoked = client.post("/internal/v1/agent/task/release-dispatch", json=body)
    assert first.status_code == second.status_code == 200, first.text
    assert cancelled.status_code == revoked.status_code == 403
    assert waiting.status_code == 200 and waiting.json()["operation_status"] == "unknown"
    assert first.json()["operation_status"] == second.json()["operation_status"] == "unknown"
    assert db.rollback.await_count == 2
    assert db.commit.await_count == 1
    assert acquired.await_count == 3
    assert reserve.call_count == 2
    dispatched.assert_awaited_once()
    assert dispatched.await_args.kwargs["repository"] == repository
    assert dispatched.await_args.kwargs["release"] == frozen
    assert dispatched.await_args.kwargs["preflight"]["physical_identity"]["target_key"] == physical.canonical_key


def test_failed_run_dispatches_only_approved_merged_revision_once(authority, monkeypatch):
    from src.orchestration.environment_leases import LeaseOutcomeKind

    frozen, repository = release_authority(authority)
    frozen["pipeline"] = DeliveryPipeline.model_validate(PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}).model_dump(
        mode="json"
    )
    grants = ["release.inspect", "release.dispatch"]
    authority.task["tool_grants"] = grants
    authority.grant["tool_grants"] = grants
    authority.policy["allowed_tools"] = grants
    authority.env["ADP_TASK_PERSONA_TOOLS"] = '{"agent-task-gpt-developer":["release.inspect","release.dispatch"]}'
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    source = frozen["configuration"]["sources"][0]["record_revision"]
    binding = {
        "task_id": authority.task["task_id"],
        "invocation_id": authority.task["invocation_id"],
        "grant_digest": authority.task["grant_digest"],
        "source_revision": source,
    }
    failure = {"binding": binding, "diagnostics": {"run_id": 45, "run_attempt": 1, "excerpt": "failed check"}}
    original = {
        "source_revision": source,
        "observed_run": {"status": "completed", "conclusion": "failure", "run_id": 45, "run_attempt": 1},
    }
    merged = {"provider": "github", "repository_id": "123", "source_revision": "c" * 40, "observed_run": None}
    pr_url = "https://github.com/example/release/pull/21"
    published = {"operation_status": "confirmed", "result": {"task_id": authority.task["task_id"], "source_revision": source}}
    review = {
        "status": "merged_unverified",
        "merge_revision": "c" * 40,
        "pr_number": 21,
        "pr_url": pr_url,
        "head_revision": "b" * 40,
        "approval": "review_observed_on_head",
        "approved_review_ids": [1],
        "merged_revision_checks": {"status": "passed", "revision": "c" * 40},
    }
    receipt_binding = binding | {"pr_number": 21, "pr_url": pr_url, "head_revision": "b" * 40}
    policy = {"head_revision": "b" * 40, "review_ids": [1], "required_approvals": 1}
    approval = {"binding": receipt_binding, "policy": policy, "request_digest": payload_digest({"binding": receipt_binding, "policy": policy})}

    def stored(partition, key):
        if key == "RELEASE#FAILURE#" + source:
            return failure
        if key == "RELEASE#REPAIR_APPROVAL#" + source:
            return approval
        return published if key == "PUBLICATION#v1" else None

    authority.repo._get.side_effect = stored
    db = SimpleNamespace(
        expire_all=lambda: None,
        commit=AsyncMock(),
        rollback=AsyncMock(),
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)),
    )
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: db
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    inspected = AsyncMock(side_effect=[original, merged, original, merged, original])
    dispatched = AsyncMock()
    physical = SimpleNamespace(canonical_key="v1:" + "f" * 64, evidence=SimpleNamespace(verified_at="2026-11-30T00:00:00Z"))
    acquired = AsyncMock(
        return_value=SimpleNamespace(kind=LeaseOutcomeKind.APPLIED, lease=SimpleNamespace(canonical_target_key=physical.canonical_key))
    )
    reserved = Mock(side_effect=[(object(), True), (object(), False)])
    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_github_release", inspected)
    monkeypatch.setattr("src.agentauth.task_release_provider.dispatch_github_release", dispatched)
    monkeypatch.setattr("src.agentauth.task_release_repair_review.observe_repair_review", AsyncMock(return_value=review))
    merged_retained = Mock()
    monkeypatch.setattr("src.agentauth.task_release_repair_approval.retain_merged_repair", merged_retained)
    monkeypatch.setattr("src.agentauth.task_release_target.resolve_release_target", AsyncMock(return_value=physical))
    monkeypatch.setattr("src.orchestration.environment_leases.acquire_lease", acquired)
    monkeypatch.setattr("src.agentauth.task_release_dispatch.reserve_release_dispatch", reserved)
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    body = {"schema_version": "1.0", "attempt": attempt, "operation_id": "repair", "operation": "dispatch", "payload": {}}
    with TestClient(app) as client:
        first = client.post("/internal/v1/agent/task/release-dispatch", json=body)
        second = client.post("/internal/v1/agent/task/release-dispatch", json=body)
        approval.clear()
        refused = client.post("/internal/v1/agent/task/release-dispatch", json=body)
    assert first.status_code == second.status_code == 200, first.text
    assert first.json()["result"]["source_revision"] == "c" * 40
    assert refused.status_code == 409
    assert reserved.call_count == 2
    assert merged_retained.call_count == 2
    assert reserved.call_args.args[3]["configuration"]["sources"][0]["record_revision"] == "c" * 40
    dispatched.assert_awaited_once()
    assert dispatched.await_args.kwargs["correlation"] == authority.task["task_id"] + "-repair-1"
    assert frozen["configuration"]["sources"][0]["record_revision"] == source
