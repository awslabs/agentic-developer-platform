"""Retain a pre-merge approval observation under the release Task authority."""

import copy
import re

from botocore.exceptions import ClientError

from src.orchestration.delivery_contract import DeliveryContract
from src.tasks.records import base_item, payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _serialize


def retain_repair_approval(repository, identity, task, frozen, publication, review):
    receipt = publication.get("result") if isinstance(publication, dict) else None
    selected = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and isinstance(receipt, dict) and ref["record_id"] == receipt.get("repository_id")
    ]
    policy = review.get("approval_policy") if isinstance(review, dict) else None
    if (
        len(selected) != 1
        or not isinstance(receipt, dict)
        or receipt.get("task_id") != identity.task_id
        or receipt.get("source_revision") != selected[0]
        or publication.get("operation_status") != "confirmed"
        or review.get("status") != "awaiting_review"
        or review.get("approval_gate") != "policy_observed"
        or review.get("approval") != "review_observed_on_head"
        or not isinstance(policy, dict)
        or policy.get("head_revision") != review.get("head_revision")
        or policy.get("head_revision") != receipt.get("provider_head")
        or review.get("pr_number") != receipt.get("number")
        or review.get("pr_url") != receipt.get("url")
        or type(policy.get("required_approvals")) is not int
        or policy["required_approvals"] < 0
        or not isinstance(policy.get("review_ids"), list)
        or not policy["review_ids"]
        or any(type(item) is not int or item < 1 for item in policy["review_ids"])
        or len(set(policy["review_ids"])) != len(policy["review_ids"])
        or len(policy["review_ids"]) < max(1, policy["required_approvals"])
        or task.get("state") not in {"accepted", "queued", "running", "waiting_for_input"}
    ):
        raise TaskStoreError("Release repair approval is not bound to the Task")
    binding = {
        "task_id": identity.task_id,
        "invocation_id": identity.invocation_id,
        "grant_digest": task["grant_digest"],
        "source_revision": selected[0],
        "pr_number": receipt["number"],
        "pr_url": receipt["url"],
        "head_revision": receipt["provider_head"],
    }
    return _retain_record(repository, identity, task, "RELEASE#REPAIR_APPROVAL#" + selected[0], {"binding": binding, "policy": policy})


def _retain_record(repository, identity, task, key, document):
    row = (
        base_item(partition=task_ops_partition(identity.task_id), sort_key=key, record_type="TASK_OPS", scope=task["scope"])
        | document
        | {
            "request_digest": payload_digest(document),
        }
    )
    existing = repository._get(row["event_id"], key)
    if existing is not None:
        if existing.get("request_digest") != row["request_digest"]:
            raise TaskStoreError("Release repair receipt changed")
        return existing
    transaction = [
        {"Put": {"TableName": repository.table_name, "Item": _serialize(row), "ConditionExpression": "attribute_not_exists(event_id)"}},
        {
            "ConditionCheck": {
                "TableName": repository.table_name,
                "Key": _serialize({"event_id": task_partition(identity.task_id), "arrived_at": "META"}),
                "ConditionExpression": "#version = :version AND runtime_attempt_id = :attempt AND #state = :state AND deadline_at > :now",
                "ExpressionAttributeNames": {"#version": "version", "#state": "state"},
                "ExpressionAttributeValues": _serialize(
                    {
                        ":version": int(task["version"]),
                        ":attempt": identity.runtime_attempt_id,
                        ":state": task["state"],
                        ":now": repository._clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                ),
            }
        },
        *repository._authority_condition_checks(snapshot=task, runtime_attempt_id=identity.runtime_attempt_id),
    ]
    try:
        repository._client.transact_write_items(TransactItems=transaction)
    except ClientError:
        current = repository._get(row["event_id"], key)
        if current is not None and current.get("request_digest") == row["request_digest"]:
            return current
        raise TaskStoreError("Release repair receipt could not be retained") from None
    return row


def require_repair_approval(task, frozen, repository, review, retained):
    binding = repository["binding"]
    sources = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == binding["repository_id"]
    ]
    receipt = retained.get("binding") if isinstance(retained, dict) else None
    policy = retained.get("policy") if isinstance(retained, dict) else None
    if (
        len(sources) != 1
        or not isinstance(receipt, dict)
        or not isinstance(policy, dict)
        or receipt.get("task_id") != task["task_id"]
        or receipt.get("invocation_id") != task["invocation_id"]
        or receipt.get("grant_digest") != task["grant_digest"]
        or receipt.get("source_revision") != sources[0]
        or receipt.get("pr_number") != review.get("pr_number")
        or receipt.get("pr_url") != review.get("pr_url")
        or receipt.get("head_revision") != review.get("head_revision")
        or policy.get("head_revision") != receipt["head_revision"]
        or type(policy.get("required_approvals")) is not int
        or policy["required_approvals"] < 0
        or not isinstance(policy.get("review_ids"), list)
        or len(policy["review_ids"]) < max(1, policy["required_approvals"])
        or any(type(item) is not int or item < 1 for item in policy["review_ids"])
        or len(set(policy["review_ids"])) != len(policy["review_ids"])
        or not isinstance(review.get("approved_review_ids"), list)
        or not set(policy["review_ids"]) <= set(review["approved_review_ids"])
        or review.get("approval") != "review_observed_on_head"
        or retained.get("request_digest") != payload_digest({"binding": receipt, "policy": policy})
    ):
        raise TaskStoreError("Release repair approval receipt is unavailable or changed")
    return retained


def verified_merged_repair(task, frozen, repository, approval, merged):
    review = merged.get("review") if isinstance(merged, dict) else None
    receipt = merged.get("binding") if isinstance(merged, dict) else None
    if not isinstance(review, dict) or not isinstance(receipt, dict):
        raise TaskStoreError("Merged repair receipt is unavailable")
    require_repair_approval(task, frozen, repository, review, approval)
    selected = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == repository["binding"]["repository_id"]
    ]
    checks = review.get("merged_revision_checks")
    revision = review.get("merge_revision")
    if (
        len(selected) != 1
        or review.get("status") != "merged_unverified"
        or not isinstance(revision, str)
        or re.fullmatch(r"[a-f0-9]{40}", revision) is None
        or revision == selected[0]
        or not isinstance(checks, dict)
        or checks.get("status") != "passed"
        or checks.get("revision") != revision
        or receipt
        != {
            "task_id": task["task_id"],
            "invocation_id": task["invocation_id"],
            "grant_digest": task["grant_digest"],
            "source_revision": selected[0],
            "merge_revision": revision,
            "approval_digest": approval["request_digest"],
        }
        or merged.get("request_digest") != payload_digest({"binding": receipt, "review": review})
    ):
        raise TaskStoreError("Merged repair receipt differs from approved revision")
    candidate = copy.deepcopy(frozen)
    source = next(
        ref
        for ref in candidate["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == repository["binding"]["repository_id"]
    )
    source["record_revision"] = revision
    candidate["pipeline"]["release_contract"]["baseline_revision"] = revision
    DeliveryContract.model_validate(candidate["pipeline"]["release_contract"])
    return candidate


def retain_merged_repair(repository, identity, task, frozen, repository_binding, approval, review):
    binding = repository_binding["binding"]
    selected = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == binding["repository_id"]
    ]
    if len(selected) != 1 or not isinstance(approval, dict):
        raise TaskStoreError("Release repair selection or approval is unavailable")
    document = {
        "binding": {
            "task_id": identity.task_id,
            "invocation_id": identity.invocation_id,
            "grant_digest": task["grant_digest"],
            "source_revision": selected[0],
            "merge_revision": review.get("merge_revision"),
            "approval_digest": approval.get("request_digest"),
        },
        "review": review,
    }
    verified_merged_repair(task, frozen, repository_binding, approval, document | {"request_digest": payload_digest(document)})
    if task.get("state") not in {"accepted", "queued", "running", "waiting_for_input"}:
        raise TaskStoreError("Release Task no longer accepts repair evidence")
    return _retain_record(repository, identity, task, "RELEASE#REPAIR_MERGED#" + selected[0], document)
