"""Retain an authenticated workflow observation in the existing Task operation store."""

import re

from botocore.exceptions import ClientError

from src.tasks.records import base_item, payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStoreError, _serialize


def retain_failure_evidence(repository, identity, task, frozen, observation):
    run = observation.get("observed_run") or {}
    diagnostics = run.get("diagnostics") or {}
    sources = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == observation.get("repository_id")
    ]
    if run.get("status") != "completed" or run.get("conclusion") not in {"failure", "timed_out", "action_required", "startup_failure"}:
        return None
    if len(sources) != 1 or observation.get("source_revision") != sources[0]:
        raise TaskStoreError("Release failure differs from frozen selection")
    if diagnostics.get("status") != "observed":
        return None
    from src.orchestration.delivery_contract import DeliveryContract

    dispatch = repository._get(task_ops_partition(identity.task_id), "RELEASE#DISPATCH#" + sources[0])
    physical = observation.get("physical_identity")
    binding = dispatch.get("binding") if isinstance(dispatch, dict) else None
    if (
        observation.get("contract_digest") != DeliveryContract.model_validate(frozen["pipeline"]["release_contract"]).digest
        or not isinstance(binding, dict)
        or binding.get("task_id") != identity.task_id
        or binding.get("invocation_id") != identity.invocation_id
        or binding.get("grant_digest") != task["grant_digest"]
        or binding.get("source_revision") != sources[0]
        or binding.get("workflow_path") != observation.get("workflow_path")
        or binding.get("workflow_blob") != observation.get("workflow_blob")
        or binding.get("dispatch_revision") != observation.get("dispatch_revision")
        or binding.get("contract_digest") != observation.get("contract_digest")
        or not isinstance(physical, dict)
        or binding.get("target_key") != physical.get("target_key")
        or physical.get("status") != "verified"
        or type(run.get("run_id")) is not int
        or run["run_id"] <= 0
        or type(run.get("run_attempt")) is not int
        or run["run_attempt"] <= 0
        or run.get("verification") == "verified"
        or (run.get("delivery_evidence") or {}).get("status") == "workflow_verified"
        or not isinstance(diagnostics.get("excerpt"), str)
        or not diagnostics["excerpt"]
        or len(diagnostics["excerpt"].encode()) > 8192
        or not isinstance(diagnostics.get("truncated"), bool)
        or task.get("state") not in {"accepted", "queued", "running", "waiting_for_input"}
    ):
        raise TaskStoreError("Release failure is not bound to the authorized dispatch")
    key = "RELEASE#FAILURE#" + sources[0]
    row = base_item(partition=task_ops_partition(identity.task_id), sort_key=key, record_type="TASK_OPS", scope=task["scope"]) | {
        "binding": {
            "task_id": identity.task_id,
            "invocation_id": identity.invocation_id,
            "grant_digest": task["grant_digest"],
            "source_revision": sources[0],
        },
        "diagnostics": {"run_id": run["run_id"], "run_attempt": run["run_attempt"], **diagnostics},
    }
    row["request_digest"] = payload_digest({"binding": row["binding"], "diagnostics": row["diagnostics"]})
    existing = repository._get(row["event_id"], key)
    if existing is not None:
        if existing.get("request_digest") != row["request_digest"]:
            raise TaskStoreError("Release failure observation changed")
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
        raise TaskStoreError("Release failure could not be retained") from None
    return row


def retain_workflow_evidence(repository, identity, task, frozen, observation, *, verify_only=False):
    from src.agentauth.task_release_provider import release_workflow_matches

    pipeline = frozen["pipeline"]
    contract = pipeline.get("release_contract")
    run = observation.get("observed_run", {})
    delivery = run.get("delivery_evidence", {})
    sources = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == observation.get("repository_id")
    ]
    selected_suites = {ref["record_id"] for ref in frozen["configuration"]["critical_suites"]}
    reports = run.get("critical_suite_reports", [])
    physical = observation.get("physical_identity")
    if not contract or delivery.get("status") != "workflow_verified":
        return None
    if (
        len(sources) != 1
        or not isinstance(physical, dict)
        or physical.get("status") != "verified"
        or not isinstance(physical.get("target_key"), str)
        or not re.fullmatch(r"v1:[a-f0-9]{64}", physical["target_key"])
        or not isinstance(physical.get("verified_at"), str)
        or not physical["verified_at"]
        or (physical.get("account_id"), physical.get("region")) != (delivery.get("account_id"), delivery.get("region"))
        or (physical.get("resource_kind"), physical.get("resource_id")) != (contract["resource_kind"], contract["resource_id"])
        or observation.get("source_revision") != sources[0]
        or observation.get("contract_digest") is None
        or not release_workflow_matches(observation, pipeline)
        or not re.fullmatch(r"[a-f0-9]{40}", observation.get("dispatch_revision", ""))
        or not re.fullmatch(r"[a-f0-9]{40}", observation.get("workflow_blob", ""))
        or type(run.get("run_id")) is not int
        or run["run_id"] <= 0
        or type(run.get("run_attempt")) is not int
        or run["run_attempt"] <= 0
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or run.get("target_binding") != "verified"
        or run.get("verification") != "verified"
        or run.get("revision_evidence", {}).get("status") != "verified"
        or run["revision_evidence"].get("source_revision") != sources[0]
        or run["revision_evidence"].get("workflow_revision") != observation["dispatch_revision"]
        or type(run["revision_evidence"].get("artifact_id")) is not int
        or run["revision_evidence"]["artifact_id"] <= 0
        or not re.fullmatch(r"[a-f0-9]{64}", run["revision_evidence"].get("archive_sha256", ""))
        or not re.fullmatch(r"[a-f0-9]{64}", delivery.get("artifact_sha256", ""))
        or not isinstance(delivery.get("evidence_ref"), str)
        or not delivery["evidence_ref"]
        or delivery.get("actual_revision") != sources[0]
        or delivery.get("target_resource_kind") != contract["resource_kind"]
        or delivery.get("target_resource_id") != contract["resource_id"]
        or not isinstance(delivery.get("account_id"), str)
        or not isinstance(delivery.get("region"), str)
        or {ref.get("suite_id") for ref in reports} != selected_suites
        or len(reports) != len(selected_suites)
        or any(ref.get("status") != "verified" for ref in reports)
    ):
        raise TaskStoreError("Release workflow receipt disagrees with frozen selection")
    from src.orchestration.delivery_contract import DeliveryContract

    if observation["contract_digest"] != DeliveryContract.model_validate(contract).digest:
        raise TaskStoreError("Release contract digest changed")
    if task.get("state") not in {"accepted", "queued", "running", "waiting_for_input"}:
        raise TaskStoreError("Release Task no longer accepts evidence")
    dispatch = repository._get(task_ops_partition(identity.task_id), "RELEASE#DISPATCH#" + sources[0])
    attempt = dispatch.get("binding", {}).get("repair_attempt") if isinstance(dispatch, dict) else None
    if (
        type(attempt) is not int
        or attempt not in {0, 1}
        or (attempt == 1 and (not frozen["configuration"].get("allow_repair") or frozen["configuration"].get("max_repair_attempts", 0) < 1))
        or dispatch.get("binding")
        != {
            "task_id": identity.task_id,
            "invocation_id": identity.invocation_id,
            "grant_digest": task["grant_digest"],
            "source_revision": sources[0],
            "workflow_path": observation["workflow_path"],
            "workflow_blob": observation["workflow_blob"],
            "dispatch_revision": observation["dispatch_revision"],
            "contract_digest": observation["contract_digest"],
            "target_key": physical["target_key"],
            "repair_attempt": attempt,
        }
    ):
        raise TaskStoreError("Release workflow receipt has no matching Task dispatch")
    key = "RELEASE#WORKFLOW_EVIDENCE#" + sources[0]
    binding = {
        "task_id": identity.task_id,
        "invocation_id": identity.invocation_id,
        "generation": identity.generation,
        "runtime_attempt_id": identity.runtime_attempt_id,
        "grant_digest": task["grant_digest"],
    }
    row = base_item(partition=task_ops_partition(identity.task_id), sort_key=key, record_type="TASK_OPS", scope=task["scope"]) | {
        "binding": binding,
        "observation": observation,
        "request_digest": payload_digest({"binding": binding, "observation": observation}),
    }
    if verify_only:
        return row
    existing = repository._get(row["event_id"], key)
    if existing is not None:
        if existing.get("request_digest") != row["request_digest"]:
            raise TaskStoreError("Release workflow receipt changed")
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
        raise TaskStoreError("Release workflow receipt could not be retained") from None
    return row
