# ruff: noqa: F811
import json
from copy import deepcopy
from pathlib import Path

import pytest

from src.agentauth.task_release_completion import require_release_completion
from src.agentauth.task_release_evidence import retain_workflow_evidence
from src.agentauth.task_release_repair_approval import verified_merged_repair
from src.orchestration.delivery_contract import DeliveryContract
from src.products.delivery_profile import DeliveryPipeline
from src.tasks.records import payload_digest, task_ops_partition
from src.tasks.store import TaskStoreError, _protected_grant_digest
from tests.agentauth.test_task_release_evidence import receipt  # noqa: F401
from tests.agentauth.test_task_release_routes import release_authority
from tests.agentauth.test_task_release_settings import PIPELINE, RELEASE_CONTRACT
from tests.agentauth.test_task_tool_authorization import authority  # noqa: F401


@pytest.fixture
def repaired(authority, receipt):
    _, _, _, _, original = receipt
    frozen, repository_binding = release_authority(authority)
    catalogue = json.loads((Path(__file__).parents[2] / "src/agentauth/codex-task-catalogue.json").read_text())
    authority.grant["harness"] = {
        "snapshot": next(value for value in catalogue["snapshots"] if json.loads(value["definition"])["key"] == "gpt-developer")
    }
    authority.grant["input"]["release_supervision"] = {"flow_id": "flow", "node_id": "node", "attempt": 1, "setting_revision": 1, "plan_version": 1}
    frozen["pipeline"] = DeliveryPipeline.model_validate(PIPELINE | {"component_id": "api", "release_contract": RELEASE_CONTRACT}).model_dump(
        mode="json"
    )
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    snapshot, identity = authority.task, authority.identity
    original_source = frozen["configuration"]["sources"][0]["record_revision"]
    approval_binding = {
        "task_id": identity.task_id,
        "invocation_id": identity.invocation_id,
        "grant_digest": snapshot["grant_digest"],
        "source_revision": original_source,
        "pr_number": 21,
        "pr_url": "https://github.com/example/release/pull/21",
        "head_revision": "b" * 40,
    }
    policy = {"head_revision": "b" * 40, "review_ids": [17], "required_approvals": 1}
    approval = {"binding": approval_binding, "policy": policy, "request_digest": payload_digest({"binding": approval_binding, "policy": policy})}
    review = {
        "status": "merged_unverified",
        "approval": "review_observed_on_head",
        "approved_review_ids": [17],
        "pr_number": 21,
        "pr_url": approval_binding["pr_url"],
        "head_revision": approval_binding["head_revision"],
        "merge_revision": "c" * 40,
        "merged_revision_checks": {"status": "passed", "revision": "c" * 40, "checks": [{"name": "integration", "check_id": 31}]},
    }
    merged_binding = {
        "task_id": identity.task_id,
        "invocation_id": identity.invocation_id,
        "grant_digest": snapshot["grant_digest"],
        "source_revision": original_source,
        "merge_revision": "c" * 40,
        "approval_digest": approval["request_digest"],
    }
    merged = {"binding": merged_binding, "review": review, "request_digest": payload_digest({"binding": merged_binding, "review": review})}
    candidate = verified_merged_repair(snapshot, frozen, repository_binding, approval, merged)
    observed = deepcopy(original)
    observed["source_revision"] = "c" * 40
    observed["contract_digest"] = DeliveryContract.model_validate(candidate["pipeline"]["release_contract"]).digest
    observed["observed_run"]["revision_evidence"]["source_revision"] = "c" * 40
    observed["observed_run"]["delivery_evidence"]["actual_revision"] = "c" * 40
    rows = {
        "RELEASE#FAILURE#" + original_source: {
            "binding": {key: approval_binding[key] for key in ("task_id", "invocation_id", "grant_digest", "source_revision")},
            "diagnostics": {"status": "observed", "run_id": 45},
        },
        "RELEASE#REPAIR_APPROVAL#" + original_source: approval,
        "RELEASE#REPAIR_MERGED#" + original_source: merged,
        "RELEASE#DISPATCH#" + "c" * 40: {
            "binding": {
                "task_id": identity.task_id,
                "invocation_id": identity.invocation_id,
                "grant_digest": snapshot["grant_digest"],
                "source_revision": "c" * 40,
                "workflow_path": observed["workflow_path"],
                "workflow_blob": observed["workflow_blob"],
                "dispatch_revision": observed["dispatch_revision"],
                "contract_digest": observed["contract_digest"],
                "target_key": observed["physical_identity"]["target_key"],
                "repair_attempt": 1,
            }
        },
    }
    authority.repo._get.side_effect = lambda partition, key: rows.get(key) if partition == task_ops_partition(identity.task_id) else None
    rows["RELEASE#WORKFLOW_EVIDENCE#" + "c" * 40] = retain_workflow_evidence(
        authority.repo, identity, snapshot, candidate, observed, verify_only=True
    )
    return authority.repo, identity, snapshot, rows


def test_completion_retains_original_failure_and_verified_merged_retest(repaired):
    from src.agentauth.task_completion_service import completion_finalization_fence, completion_policy, require_completion_receipt

    repository, identity, snapshot, rows = repaired
    assert completion_policy(repository, snapshot) == "validated-change"
    require_completion_receipt(repository, identity, snapshot)
    assert completion_finalization_fence(repository, identity, snapshot, "a" * 64) is None
    document = require_release_completion(repository, identity, snapshot)
    evidence = json.loads(document["content"])
    assert evidence["source_revision"] == "c" * 40
    assert evidence["repair"]["original_source_revision"] == "a" * 40
    assert evidence["repair"]["merged_revision_checks"]["checks"][0]["check_id"] == 31
    assert evidence["revision_evidence"]["source_revision"] == "c" * 40
    assert evidence["publication_status"] == "pending"


@pytest.mark.asyncio
async def test_host_completion_uses_release_evidence_without_open_publication(repaired, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.agentauth import task_tool_routes

    repository, identity, snapshot, _ = repaired
    monkeypatch.setattr("src.tasks.routes.get_store", lambda: SimpleNamespace(repository=repository))
    monkeypatch.setattr(task_tool_routes, "TaskServicePolicyStore", lambda **kwargs: None)
    monkeypatch.setattr(task_tool_routes, "require_current_owner", AsyncMock())
    monkeypatch.setattr(task_tool_routes, "authorize_tool", lambda *args: {"task": snapshot})
    monkeypatch.setattr(task_tool_routes, "authenticate_task_attempt", AsyncMock(return_value=identity))
    result = await task_tool_routes.verify_developer_completion(None, identity, None)
    assert result == {"schema_version": "1.0", "task_id": identity.task_id, "status": "verified", "completion_kind": "release"}


@pytest.mark.parametrize("advisory", [True, False])
def test_bound_supervisor_guidance_is_not_a_requirement_amendment(repaired, monkeypatch, advisory):
    repository, identity, snapshot, _ = repaired
    grant = repository._get_authority(None, None)
    snapshot["command_sequence"] = 1
    command = {"kind": "input", "author": "human:owner"}
    if advisory:
        command.update(supervisor_binding=grant["input"]["release_supervision"] | {"check_id": "check"}, author="system:flow-supervisor:check")
    monkeypatch.setattr("src.tasks.task_commands.TaskCommands.commands", lambda self, task_id: [command])
    if advisory:
        assert require_release_completion(repository, identity, snapshot)["name"] == "release-evidence.json"
    else:
        with pytest.raises(TaskStoreError, match="Amended release requirements"):
            require_release_completion(repository, identity, snapshot)


def test_completion_refuses_repaired_source_without_journaled_attempt(repaired):
    repository, identity, snapshot, rows = repaired
    rows["RELEASE#DISPATCH#" + "c" * 40]["binding"]["repair_attempt"] = 0
    with pytest.raises(TaskStoreError, match="repair attempt"):
        require_release_completion(repository, identity, snapshot)


@pytest.mark.parametrize(
    "missing", ["failure", "approval", "merge", "dispatch", "retest", "approval_changed", "checks_changed", "suite_failed", "target_changed"]
)
def test_completion_rejects_missing_approval_or_merged_revision_evidence(repaired, missing):
    repository, identity, snapshot, rows = repaired
    keys = {
        "failure": "RELEASE#FAILURE#" + "a" * 40,
        "approval": "RELEASE#REPAIR_APPROVAL#" + "a" * 40,
        "merge": "RELEASE#REPAIR_MERGED#" + "a" * 40,
        "dispatch": "RELEASE#DISPATCH#" + "c" * 40,
        "retest": "RELEASE#WORKFLOW_EVIDENCE#" + "c" * 40,
    }
    if missing in keys:
        rows.pop(keys[missing])
    elif missing == "approval_changed":
        rows[keys["approval"]]["policy"]["review_ids"] = [18]
    elif missing == "checks_changed":
        rows[keys["merge"]]["review"]["merged_revision_checks"]["status"] = "failed_or_pending"
    elif missing == "suite_failed":
        rows[keys["retest"]]["observation"]["observed_run"]["critical_suite_reports"][0]["status"] = "failed"
    else:
        rows[keys["retest"]]["observation"]["physical_identity"]["account_id"] = "999999999999"
    with pytest.raises(TaskStoreError):
        require_release_completion(repository, identity, snapshot)
