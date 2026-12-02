from types import SimpleNamespace

import pytest

from src.agentauth.task_release_repair_approval import (
    require_repair_approval,
    retain_merged_repair,
    retain_repair_approval,
    verified_merged_repair,
)
from src.tasks.store import TaskStoreError
from tests.agentauth.test_task_release_evidence import ATTEMPT, TASK_ID, Repository
from tests.agentauth.test_task_release_settings import RELEASE_CONTRACT, SOURCE_SHA


@pytest.fixture
def approval():
    repository = Repository()
    identity = SimpleNamespace(task_id=TASK_ID, invocation_id="invocation", runtime_attempt_id=ATTEMPT)
    task = {
        "task_id": TASK_ID,
        "invocation_id": "invocation",
        "scope": {"tenant": "tenant", "canonical_principal": "human:owner"},
        "state": "running",
        "version": 3,
        "grant_digest": "a" * 64,
    }
    frozen = {"configuration": {"sources": [{"record_type": "repository_commit", "record_id": "123", "record_revision": SOURCE_SHA}]}}
    publication = {
        "operation_status": "confirmed",
        "result": {
            "task_id": TASK_ID,
            "repository_id": "123",
            "source_revision": SOURCE_SHA,
            "number": 21,
            "url": "https://github.com/example/release/pull/21",
            "provider_head": "b" * 40,
        },
    }
    review = {
        "status": "awaiting_review",
        "approval_gate": "policy_observed",
        "approval": "review_observed_on_head",
        "head_revision": "b" * 40,
        "pr_number": 21,
        "pr_url": publication["result"]["url"],
        "approval_policy": {"head_revision": "b" * 40, "review_ids": [123], "required_approvals": 1},
    }
    return repository, identity, task, frozen, publication, review


def test_premerge_policy_is_durable_and_idempotent(approval):
    repository, identity, task, frozen, publication, review = approval
    retained = retain_repair_approval(*approval)
    assert retained["binding"]["source_revision"] == SOURCE_SHA
    assert retained["binding"]["head_revision"] == "b" * 40
    assert retained["policy"]["review_ids"] == [123]
    assert retain_repair_approval(*approval) == retained
    assert len(repository.transactions) == 1
    repository.lost_ack = True
    assert retain_repair_approval(*approval) == retained
    assert len(repository.transactions) == 1


def test_lost_ack_recovers_only_matching_receipt(approval):
    repository, identity, task, frozen, publication, review = approval
    repository.lost_ack = True
    assert retain_repair_approval(*approval)["policy"]["review_ids"] == [123]
    assert len(repository.transactions) == 1
    review["approval_policy"]["review_ids"] = [124]
    with pytest.raises(TaskStoreError, match="changed"):
        retain_repair_approval(*approval)


@pytest.mark.parametrize("changed", ["none", "head", "review", "grant", "digest", "count", "pr"])
def test_merged_preview_requires_unchanged_task_bound_premerge_receipt(approval, changed):
    repository, identity, task, frozen, publication, review = approval
    retained = retain_repair_approval(*approval)
    review["approved_review_ids"] = [123]
    assert require_repair_approval(task, frozen, {"binding": {"repository_id": "123"}}, review, retained) == retained
    if changed == "none":
        retained = None
    elif changed == "head":
        review["head_revision"] = "c" * 40
    elif changed == "review":
        review["approved_review_ids"] = [124]
    elif changed == "grant":
        task["grant_digest"] = "d" * 64
    elif changed == "digest":
        retained["request_digest"] = "d" * 64
    elif changed == "count":
        retained["policy"]["required_approvals"] = 2
    else:
        review["pr_number"] = 22
    with pytest.raises(TaskStoreError, match="unavailable or changed"):
        require_repair_approval(task, frozen, {"binding": {"repository_id": "123"}}, review, retained)


@pytest.mark.parametrize("changed", ["none", "approval", "head", "review", "checks", "revision", "grant"])
def test_merged_receipt_pins_only_the_approved_retested_revision(approval, changed):
    repository, identity, task, frozen, publication, review = approval
    frozen["pipeline"] = {"release_contract": RELEASE_CONTRACT.copy()}
    selected = frozen["configuration"]["sources"][0]["record_revision"]
    frozen["pipeline"]["release_contract"]["baseline_revision"] = selected
    bound = {"binding": {"repository_id": "123"}}
    premerge = retain_repair_approval(*approval)
    review.update(
        status="merged_unverified",
        approval_gate="unverified",
        merge_revision="c" * 40,
        approved_review_ids=[123],
        merged_revision_checks={"status": "passed", "revision": "c" * 40, "checks": [{"name": "integration", "check_id": 9}]},
    )
    merged = retain_merged_repair(repository, identity, task, frozen, bound, premerge, review)
    candidate = verified_merged_repair(task, frozen, bound, premerge, merged)
    assert candidate["configuration"]["sources"][0]["record_revision"] == "c" * 40
    assert candidate["pipeline"]["release_contract"]["baseline_revision"] == "c" * 40
    assert frozen["configuration"]["sources"][0]["record_revision"] == selected
    assert retain_merged_repair(repository, identity, task, frozen, bound, premerge, review) == merged
    if changed == "none":
        merged = None
    elif changed == "approval":
        premerge = None
    elif changed == "head":
        merged["review"]["head_revision"] = "d" * 40
    elif changed == "review":
        merged["review"]["approved_review_ids"] = []
    elif changed == "checks":
        merged["review"]["merged_revision_checks"]["status"] = "missing_report"
    elif changed == "revision":
        merged["binding"]["merge_revision"] = "d" * 40
    else:
        task["grant_digest"] = "d" * 64
    with pytest.raises(TaskStoreError):
        verified_merged_repair(task, frozen, bound, premerge, merged)


@pytest.mark.parametrize("changed", ["task", "publication", "head", "policy", "state", "source", "review"])
def test_unverified_or_changed_approval_is_not_retained(approval, changed):
    repository, identity, task, frozen, publication, review = approval
    if changed == "task":
        publication["result"]["task_id"] = "other"
    elif changed == "publication":
        publication["operation_status"] = "pending"
    elif changed == "head":
        review["head_revision"] = "c" * 40
    elif changed == "policy":
        review["approval_gate"] = "unverified"
    elif changed == "state":
        task["state"] = "cancelled"
    elif changed == "source":
        frozen["configuration"]["sources"][0]["record_revision"] = "d" * 40
    else:
        review["status"] = "merged_unverified"
    with pytest.raises(TaskStoreError, match="not bound"):
        retain_repair_approval(*approval)
    assert not repository.transactions
