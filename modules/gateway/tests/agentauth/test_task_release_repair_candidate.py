# ruff: noqa: F811
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agentauth import task_tool_routes as routes
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_release_repair_candidate import repair_candidate
from src.products.delivery_profile import DeliveryPipeline
from src.tasks.records import payload_digest
from src.tasks.store import TaskStoreError, _protected_grant_digest
from tests.agentauth.test_task_release_routes import release_authority
from tests.agentauth.test_task_release_settings import PIPELINE, RELEASE_CONTRACT
from tests.agentauth.test_task_tool_authorization import authority  # noqa: F401


@pytest.fixture
def candidate(authority):
    frozen, repository = release_authority(authority)
    frozen["pipeline"]["release_contract"] = deepcopy(RELEASE_CONTRACT)
    source = frozen["configuration"]["sources"][0]["record_revision"]
    task = authority.task
    failure = {
        "binding": {
            "task_id": task["task_id"],
            "invocation_id": task["invocation_id"],
            "grant_digest": task["grant_digest"],
            "source_revision": source,
        },
        "diagnostics": {"run_id": 45, "run_attempt": 1, "excerpt": "failure"},
    }
    observation = {"observed_run": {"status": "completed", "conclusion": "failure", "run_id": 45, "run_attempt": 1}}
    review = {
        "status": "merged_unverified",
        "merge_revision": "c" * 40,
        "approval": "review_observed_on_head",
        "approval_gate": "unverified",
        "pr_number": 21,
        "pr_url": "https://github.com/example/release/pull/21",
        "head_revision": "b" * 40,
        "approved_review_ids": [1],
        "merged_revision_checks": {"status": "passed", "revision": "c" * 40},
    }
    binding = {
        "task_id": task["task_id"],
        "invocation_id": task["invocation_id"],
        "grant_digest": task["grant_digest"],
        "source_revision": source,
        "pr_number": 21,
        "pr_url": review["pr_url"],
        "head_revision": "b" * 40,
    }
    policy = {"head_revision": "b" * 40, "review_ids": [1], "required_approvals": 1}
    approval = {"binding": binding, "policy": policy, "request_digest": payload_digest({"binding": binding, "policy": policy})}
    return task, frozen, repository, failure, observation, review, approval


def test_candidate_pins_merged_revision_without_mutating_task_grant(candidate):
    task, frozen, repository, failure, observation, review, approval = candidate
    snapshot = deepcopy(frozen)
    updated, correlation = repair_candidate(
        task=task, frozen=frozen, repository=repository, failure=failure, observation=observation, review=review, approval_receipt=approval
    )
    assert frozen == snapshot
    assert updated["configuration"]["sources"][0]["record_revision"] == "c" * 40
    assert updated["pipeline"]["release_contract"]["baseline_revision"] == "c" * 40
    assert correlation == task["task_id"] + "-repair-1"
    assert review["approval_gate"] == "unverified"


@pytest.mark.parametrize(
    "changed", ["permission", "attempts", "source", "contract", "failure", "run", "review", "revision", "checks", "approval", "stale_review"]
)
def test_unbound_repair_revision_cannot_be_previewed(candidate, changed):
    task, frozen, repository, failure, observation, review, approval = candidate
    if changed == "permission":
        frozen["configuration"]["allow_repair"] = False
    elif changed == "attempts":
        frozen["configuration"]["max_repair_attempts"] = 0
    elif changed == "source":
        repository["binding"]["source_revision"] = "d" * 40
    elif changed == "contract":
        frozen["pipeline"]["release_contract"]["baseline_revision"] = "d" * 40
    elif changed == "failure":
        failure["binding"]["grant_digest"] = "d" * 64
    elif changed == "run":
        observation["observed_run"]["run_attempt"] = 2
    elif changed == "review":
        review["approval"] = "unverified"
    elif changed == "revision":
        review["merge_revision"] = "not-a-commit"
    elif changed == "approval":
        approval = None
    elif changed == "stale_review":
        review["approved_review_ids"] = [2]
    else:
        review["merged_revision_checks"]["status"] = "missing_report"
    with pytest.raises((OperationRefusedError, TaskStoreError)):
        repair_candidate(
            task=task, frozen=frozen, repository=repository, failure=failure, observation=observation, review=review, approval_receipt=approval
        )


def test_release_inspect_preflights_only_the_bound_merged_revision(authority, monkeypatch):
    frozen, _ = release_authority(authority)
    frozen["pipeline"] = DeliveryPipeline.model_validate(PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}).model_dump(
        mode="json"
    )
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    original = {
        "source_revision": "a" * 40,
        "observed_run": {"run_id": 45, "run_attempt": 1, "status": "completed", "conclusion": "failure"},
    }
    updated = {"source_revision": "c" * 40, "observed_run": None, "dispatch_ref": "main"}
    failure = {
        "binding": {
            "task_id": authority.task["task_id"],
            "invocation_id": authority.task["invocation_id"],
            "grant_digest": authority.task["grant_digest"],
            "source_revision": "a" * 40,
        },
        "diagnostics": {"run_id": 45, "run_attempt": 1},
    }
    review = {
        "status": "merged_unverified",
        "approval": "review_observed_on_head",
        "approval_gate": "unverified",
        "pr_number": 21,
        "pr_url": "https://github.com/example/release/pull/21",
        "head_revision": "b" * 40,
        "approved_review_ids": [1],
        "merge_revision": "c" * 40,
        "merged_revision_checks": {"revision": "c" * 40, "status": "passed"},
    }
    receipt = {
        "task_id": authority.task["task_id"],
        "invocation_id": authority.task["invocation_id"],
        "grant_digest": authority.task["grant_digest"],
        "source_revision": "a" * 40,
        "pr_number": 21,
        "pr_url": review["pr_url"],
        "head_revision": "b" * 40,
    }
    policy = {"head_revision": "b" * 40, "review_ids": [1], "required_approvals": 1}
    approval = {"binding": receipt, "policy": policy, "request_digest": payload_digest({"binding": receipt, "policy": policy})}

    def stored(partition, key):
        if key == "RELEASE#FAILURE#" + "a" * 40:
            return failure
        if key == "RELEASE#REPAIR_APPROVAL#" + "a" * 40:
            return approval
        if key == "RELEASE#DISPATCH#" + "a" * 40 or key == "RELEASE#DISPATCH#" + "c" * 40:
            return None
        return {"operation_status": "confirmed"}

    authority.repo._get.side_effect = stored
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: SimpleNamespace(expire_all=lambda: None)
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    inspected = AsyncMock(side_effect=[original, updated])
    monkeypatch.setattr("src.agentauth.task_release_provider.inspect_github_release", inspected)
    monkeypatch.setattr("src.agentauth.task_release_target.resolve_release_target", AsyncMock(return_value=object()))
    bound = Mock()
    monkeypatch.setattr("src.agentauth.task_release_target.bind_release_observation", bound)
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_failure_evidence", Mock())
    retained = Mock()
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_workflow_evidence", retained)
    monkeypatch.setattr("src.agentauth.task_release_repair_review.observe_repair_review", AsyncMock(return_value=review))
    merged_retained = Mock()
    monkeypatch.setattr("src.agentauth.task_release_repair_approval.retain_merged_repair", merged_retained)
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/agent/task/release-inspect",
            json={"schema_version": "1.0", "attempt": attempt, "operation_id": "repaired", "operation": "inspect", "payload": {}},
        )
        assert inspected.await_count == 2
        inspected.side_effect = None
        inspected.return_value = original
        saved_approval = approval.copy()
        approval.clear()
        refused = client.post(
            "/internal/v1/agent/task/release-inspect",
            json={"schema_version": "1.0", "attempt": attempt, "operation_id": "missing-approval", "operation": "inspect", "payload": {}},
        )
    assert response.status_code == 200, response.text
    assert refused.status_code == 409
    assert merged_retained.call_count == 1
    assert response.json()["result"]["repair_preflight"]["source_revision"] == "c" * 40
    assert inspected.await_count == 3
    assert inspected.call_args_list[0].kwargs["release"] == frozen
    assert inspected.call_args_list[1].kwargs["release"]["pipeline"]["release_contract"]["baseline_revision"] == "c" * 40
    assert inspected.call_args_list[1].kwargs["correlation"] == authority.task["task_id"] + "-repair-1"
    assert frozen["configuration"]["sources"][0]["record_revision"] == "a" * 40

    approval.update(saved_approval)
    repaired = {"source_revision": "c" * 40, "observed_run": {"status": "completed", "conclusion": "success"}}
    inspected.side_effect = [original, repaired]
    with TestClient(app) as client:
        observed = client.post(
            "/internal/v1/agent/task/release-inspect",
            json={"schema_version": "1.0", "attempt": attempt, "operation_id": "observed-repair", "operation": "inspect", "payload": {}},
        )
    assert observed.status_code == 200, observed.text
    assert observed.json()["result"]["repair_preflight"]["source_revision"] == "c" * 40
    assert bound.call_args.args[0] == repaired
    assert retained.call_args.args[3]["configuration"]["sources"][0]["record_revision"] == "c" * 40
    assert retained.call_args.args[4] == repaired
    assert merged_retained.call_count == 2


def test_release_inspect_retains_only_premerge_policy_observation(authority, monkeypatch):
    frozen, _ = release_authority(authority)
    frozen["pipeline"] = DeliveryPipeline.model_validate(PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}).model_dump(
        mode="json"
    )
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    source = frozen["configuration"]["sources"][0]["record_revision"]
    publication = {"operation_status": "confirmed", "result": {"task_id": authority.task["task_id"], "source_revision": source}}
    failure = {"binding": {"task_id": authority.task["task_id"]}}
    authority.repo._get.side_effect = lambda partition, key: {"RELEASE#FAILURE#" + source: failure, "PUBLICATION#v1": publication}.get(key)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: SimpleNamespace(expire_all=lambda: None)
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: object())
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: authority.policies)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", authority.env["ADP_TASK_PERSONA_TOOLS"])
    monkeypatch.setattr(
        "src.agentauth.task_release_provider.inspect_github_release",
        AsyncMock(return_value={"source_revision": source, "observed_run": {"status": "completed", "conclusion": "failure"}}),
    )
    monkeypatch.setattr("src.agentauth.task_release_target.resolve_release_target", AsyncMock(return_value=object()))
    monkeypatch.setattr("src.agentauth.task_release_target.bind_release_observation", Mock())
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_failure_evidence", Mock())
    monkeypatch.setattr("src.agentauth.task_release_evidence.retain_workflow_evidence", Mock())
    review = {"status": "awaiting_review", "approval_gate": "policy_observed", "approval_policy": {"head_revision": "b" * 40}}
    monkeypatch.setattr("src.agentauth.task_release_repair_review.observe_repair_review", AsyncMock(return_value=review))
    retained = Mock()
    monkeypatch.setattr("src.agentauth.task_release_repair_approval.retain_repair_approval", retained)
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/agent/task/release-inspect",
            json={"schema_version": "1.0", "attempt": attempt, "operation_id": "premerge", "operation": "inspect", "payload": {}},
        )
    assert response.status_code == 200, response.text
    retained.assert_called_once_with(authority.repo, authority.identity, authority.task, frozen, publication, review)
