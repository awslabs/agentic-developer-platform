"""Journal a leased Task release intent before any provider write."""

import re

from botocore.exceptions import ClientError

from src.orchestration.delivery_contract import DeliveryContract
from src.tasks.records import base_item, payload_digest, task_authority_partition, task_ops_partition, task_partition, task_run_grant_sort_key
from src.tasks.store import TaskStoreError, _protected_grant_digest, _serialize


def release_dispatch_journal(repository, identity, task, frozen, binding):
    sources = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == binding["repository_id"]
    ]
    if len(sources) != 1:
        raise TaskStoreError("Release source selection changed")
    row = repository._get(task_ops_partition(identity.task_id), "RELEASE#DISPATCH#" + sources[0])
    if row is None:
        return None
    expected = {
        "task_id": identity.task_id,
        "invocation_id": identity.invocation_id,
        "grant_digest": task["grant_digest"],
        "source_revision": sources[0],
    }
    if any(row.get("binding", {}).get(key) != value for key, value in expected.items()):
        raise TaskStoreError("Release dispatch journal belongs to another Task")
    observed = repository._get(task_ops_partition(identity.task_id), "RELEASE#DISPATCH_OBSERVED#" + sources[0])
    if observed is not None and observed.get("binding") != row["binding"]:
        raise TaskStoreError("Release observed run belongs to another dispatch")
    return {**row, "observed": observed}


def reserve_release_dispatch(repository, identity, task, frozen, preflight, lease, *, repair_attempt=0):
    from src.agentauth.task_release_provider import release_workflow_matches

    contract = frozen["pipeline"].get("release_contract")
    selected = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == preflight.get("repository_id")
    ]
    physical = preflight.get("physical_identity")
    if (
        not contract
        or len(selected) != 1
        or preflight.get("source_revision") != selected[0]
        or preflight.get("observed_run") is not None
        or preflight.get("contract_digest") != DeliveryContract.model_validate(contract).digest
        or not release_workflow_matches(preflight, frozen["pipeline"])
        or not isinstance(preflight.get("dispatch_revision"), str)
        or re.fullmatch(r"[a-f0-9]{40}", preflight["dispatch_revision"]) is None
        or not isinstance(preflight.get("workflow_blob"), str)
        or re.fullmatch(r"[a-f0-9]{40}", preflight["workflow_blob"]) is None
        or not isinstance(physical, dict)
        or physical.get("status") != "verified"
        or physical.get("target_key") != lease.canonical_target_key
        or not lease.held
        or type(repair_attempt) is not int
        or repair_attempt not in {0, 1}
        or (repair_attempt == 1 and (not frozen["configuration"].get("allow_repair") or frozen["configuration"].get("max_repair_attempts", 0) < 1))
        or lease.owner_org_id != identity.tenant
        or lease.owner_action_id != "task:" + identity.task_id
        or lease.owner_generation != identity.generation
        or task.get("state") not in {"accepted", "queued", "running", "waiting_for_input"}
    ):
        raise TaskStoreError("Release dispatch preflight or target lease is unavailable")
    binding = {
        "task_id": identity.task_id,
        "invocation_id": identity.invocation_id,
        "grant_digest": task["grant_digest"],
        "source_revision": selected[0],
        "workflow_path": preflight["workflow_path"],
        "workflow_blob": preflight["workflow_blob"],
        "dispatch_revision": preflight["dispatch_revision"],
        "contract_digest": preflight["contract_digest"],
        "target_key": lease.canonical_target_key,
        "repair_attempt": repair_attempt,
    }
    key = "RELEASE#DISPATCH#" + selected[0]
    row = base_item(partition=task_ops_partition(identity.task_id), sort_key=key, record_type="TASK_OPS", scope=task["scope"]) | {
        "binding": binding,
        "request_digest": payload_digest(binding),
        "operation_status": "unknown",
        "automatic_replay_permitted": False,
    }
    existing = repository._get(row["event_id"], key)
    if existing is not None:
        if existing.get("request_digest") != row["request_digest"]:
            raise TaskStoreError("Release dispatch intent changed")
        return existing, False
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
            return current, False
        raise TaskStoreError("Release dispatch intent could not be retained") from None
    return row, True


def retain_undispatched_release(repository, task, dispatch):
    binding = dispatch["binding"]
    key = "RELEASE#DISPATCH_ABSENT#" + binding["source_revision"]
    row = base_item(partition=task_ops_partition(binding["task_id"]), sort_key=key, record_type="TASK_OPS", scope=task["scope"]) | {
        "binding": binding,
        "reason": "provider_effect_not_started",
    }
    repository._client.transact_write_items(
        TransactItems=[
            {"Put": {"TableName": repository.table_name, "Item": _serialize(row), "ConditionExpression": "attribute_not_exists(event_id)"}},
            {
                "ConditionCheck": {
                    "TableName": repository.table_name,
                    "Key": _serialize({"event_id": row["event_id"], "arrived_at": "RELEASE#DISPATCH#" + binding["source_revision"]}),
                    "ConditionExpression": "request_digest = :digest",
                    "ExpressionAttributeValues": _serialize({":digest": dispatch["request_digest"]}),
                }
            },
        ]
    )


def reconcile_release_dispatch(repository, identity, task, frozen, observation):
    """Record a provider-correlated run; a missing run never permits replay."""
    source = observation.get("source_revision")
    selected = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == observation.get("repository_id")
    ]
    dispatch = repository._get(task_ops_partition(identity.task_id), "RELEASE#DISPATCH#" + str(source))
    if dispatch is None:
        return None
    binding = dispatch.get("binding")
    physical = observation.get("physical_identity")
    if (
        len(selected) != 1
        or selected[0] != source
        or not isinstance(binding, dict)
        or binding.get("task_id") != identity.task_id
        or binding.get("invocation_id") != identity.invocation_id
        or binding.get("grant_digest") != task["grant_digest"]
        or binding.get("source_revision") != source
        or binding.get("workflow_path") != observation.get("workflow_path")
        or binding.get("workflow_blob") != observation.get("workflow_blob")
        or binding.get("dispatch_revision") != observation.get("dispatch_revision")
        or binding.get("contract_digest") != observation.get("contract_digest")
        or not isinstance(physical, dict)
        or physical.get("status") != "verified"
        or binding.get("target_key") != physical.get("target_key")
    ):
        raise TaskStoreError("Release dispatch reconciliation differs from the journal")
    run = observation.get("observed_run")
    if run is None:
        return {"status": "unknown", "automatic_replay_permitted": False}
    if (
        not isinstance(run, dict)
        or type(run.get("run_id")) is not int
        or run["run_id"] < 1
        or type(run.get("run_attempt")) is not int
        or run["run_attempt"] < 1
        or run.get("status") not in {"queued", "in_progress", "completed", "waiting", "pending", "requested"}
        or task.get("state") not in {"accepted", "queued", "running", "waiting_for_input"}
    ):
        raise TaskStoreError("Release dispatch run cannot be reconciled")
    receipt = {"binding": binding, "run_id": run["run_id"], "run_attempt": run["run_attempt"]}
    key = "RELEASE#DISPATCH_OBSERVED#" + source
    row = base_item(partition=task_ops_partition(identity.task_id), sort_key=key, record_type="TASK_OPS", scope=task["scope"]) | {
        **receipt,
        "request_digest": payload_digest(receipt),
    }
    existing = repository._get(row["event_id"], key)
    if existing is not None:
        if existing.get("binding") != binding or existing.get("run_id") != run["run_id"]:
            raise TaskStoreError("Release dispatch observation changed")
        return {"status": "observed", "run_id": existing["run_id"], "run_attempt": existing["run_attempt"], "automatic_replay_permitted": False}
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
        if current is None or current.get("binding") != binding or current.get("run_id") != run["run_id"]:
            raise TaskStoreError("Release dispatch observation could not be retained") from None
    return {"status": "observed", "run_id": run["run_id"], "run_attempt": run["run_attempt"], "automatic_replay_permitted": False}


def interrupted_release_work(repository, identity, task):
    grant = repository._get_authority(
        task_authority_partition(identity.tenant),
        task_run_grant_sort_key(invocation_id=identity.invocation_id, generation=identity.generation),
    )
    if not grant or _protected_grant_digest(grant) != task.get("grant_digest"):
        return None
    frozen = grant.get("input", {}).get("release_settings")
    binding = grant.get("repository_binding", {}).get("binding", {})
    if not isinstance(frozen, dict) or not isinstance(binding, dict):
        return None
    sources = [
        ref["record_revision"]
        for ref in frozen.get("configuration", {}).get("sources", [])
        if ref.get("record_type") == "repository_commit" and ref.get("record_id") == binding.get("repository_id")
    ]
    if len(sources) != 1 or not isinstance(sources[0], str) or not re.fullmatch(r"[a-f0-9]{40}", sources[0]):
        return None
    original = sources[0]
    merged = repository._get(task_ops_partition(identity.task_id), "RELEASE#REPAIR_MERGED#" + original)
    revisions = [original]
    if isinstance(merged, dict) and merged.get("binding", {}).get("grant_digest") == task["grant_digest"]:
        revised = merged["binding"].get("merge_revision")
        if isinstance(revised, str) and re.fullmatch(r"[a-f0-9]{40}", revised):
            revisions.insert(0, revised)
    for revision in revisions:
        dispatch = repository._get(task_ops_partition(identity.task_id), "RELEASE#DISPATCH#" + revision)
        bound = dispatch.get("binding") if isinstance(dispatch, dict) else None
        if not isinstance(bound, dict) or any(
            bound.get(key) != value
            for key, value in {
                "task_id": identity.task_id,
                "invocation_id": identity.invocation_id,
                "grant_digest": task["grant_digest"],
                "source_revision": revision,
            }.items()
        ):
            continue
        observed = repository._get(task_ops_partition(identity.task_id), "RELEASE#DISPATCH_OBSERVED#" + revision)
        if isinstance(observed, dict) and observed.get("binding") == bound and type(observed.get("run_id")) is int and observed["run_id"] > 0:
            return "sent", f"Provider workflow run {observed['run_id']} was observed; current provider status needs reconciliation."
        return "unknown", "Release dispatch was journaled; provider outcome needs reconciliation."
    return None
