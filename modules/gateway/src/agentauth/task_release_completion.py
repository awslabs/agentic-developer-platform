"""Complete a release only with an immutable, Task-bound provider receipt."""

import json

from src.tasks.records import task_authority_partition, task_ops_partition, task_run_grant_sort_key
from src.tasks.store import TaskStoreError, _protected_grant_digest


def require_release_completion(repository, identity, snapshot):
    from src.tasks.task_commands import TaskCommands

    grant = repository._get_authority(
        task_authority_partition(identity.tenant),
        task_run_grant_sort_key(invocation_id=identity.invocation_id, generation=identity.generation),
    )
    if not grant or _protected_grant_digest(grant) != snapshot.get("grant_digest"):
        raise TaskStoreError("Release authority changed")
    commands = TaskCommands(repository).commands(identity.task_id) if snapshot.get("command_sequence", 0) else []
    for command in commands:
        if command.get("kind") != "input":
            continue
        advisory = command.get("supervisor_binding")
        if (
            not isinstance(advisory, dict)
            or not advisory.get("check_id")
            or command.get("author") != "system:flow-supervisor:" + advisory["check_id"]
            or {key: value for key, value in advisory.items() if key != "check_id"} != grant.get("input", {}).get("release_supervision")
        ):
            raise TaskStoreError("Amended release requirements need a new admitted configuration")
    from src.agentauth.task_release_settings import validate_frozen_release_settings

    frozen = grant.get("input", {}).get("release_settings")
    if not validate_frozen_release_settings(
        frozen,
        selection=snapshot["input_payload"].get("inputs", {}).get("release"),
        scope=grant.get("input", {}).get("work_scope"),
        repository=grant.get("repository_binding"),
    ):
        raise TaskStoreError("Release input is not bound to the admitted Product")
    repository_id = grant["repository_binding"]["binding"]["repository_id"]
    selected = [
        ref["record_revision"]
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == repository_id
    ]
    if len(selected) != 1:
        raise TaskStoreError("Release source selection changed")
    retained = repository._get(task_ops_partition(identity.task_id), "RELEASE#WORKFLOW_EVIDENCE#" + selected[0])
    repair = None
    if not retained and frozen["configuration"].get("allow_repair") and frozen["configuration"].get("max_repair_attempts", 0) >= 1:
        from src.agentauth.task_release_repair_approval import verified_merged_repair

        failure = repository._get(task_ops_partition(identity.task_id), "RELEASE#FAILURE#" + selected[0])
        if (
            not isinstance(failure, dict)
            or failure.get("binding")
            != {
                "task_id": identity.task_id,
                "invocation_id": identity.invocation_id,
                "grant_digest": snapshot["grant_digest"],
                "source_revision": selected[0],
            }
            or not isinstance(failure.get("diagnostics"), dict)
            or failure["diagnostics"].get("status") != "observed"
        ):
            raise TaskStoreError("No bound diagnosed release failure is retained")
        approval = repository._get(task_ops_partition(identity.task_id), "RELEASE#REPAIR_APPROVAL#" + selected[0])
        merged = repository._get(task_ops_partition(identity.task_id), "RELEASE#REPAIR_MERGED#" + selected[0])
        frozen = verified_merged_repair(snapshot, frozen, grant["repository_binding"], approval, merged)
        repair = {
            "original_source_revision": selected[0],
            "pr_number": merged["review"]["pr_number"],
            "pr_url": merged["review"]["pr_url"],
            "reviewed_head_revision": merged["review"]["head_revision"],
            "approval_policy": approval["policy"],
            "merged_revision_checks": merged["review"]["merged_revision_checks"],
        }
        selected = [merged["review"]["merge_revision"]]
        retained = repository._get(task_ops_partition(identity.task_id), "RELEASE#WORKFLOW_EVIDENCE#" + selected[0])
    if not retained:
        raise TaskStoreError("No provider-verified release receipt is retained")
    dispatch = repository._get(task_ops_partition(identity.task_id), "RELEASE#DISPATCH#" + selected[0])
    if not isinstance(dispatch, dict) or dispatch.get("binding", {}).get("repair_attempt") != (1 if repair is not None else 0):
        raise TaskStoreError("Release dispatch repair attempt differs from approved source")
    from src.agentauth.task_release_evidence import retain_workflow_evidence

    expected = retain_workflow_evidence(repository, identity, snapshot, frozen, retained.get("observation", {}), verify_only=True)
    if expected is None or any(retained.get(key) != expected[key] for key in expected):
        raise TaskStoreError("Release provider receipt differs from current Task")
    observation = expected["observation"]
    run = observation["observed_run"]
    evidence = run["delivery_evidence"]
    document = {
        "schema_version": "1.0",
        "publication_status": "pending",
        "task_id": identity.task_id,
        "source_revision": selected[0],
        "repository_id": repository_id,
        "environment_id": frozen["pipeline"]["environment_id"],
        "physical_target": observation["physical_identity"],
        "workflow": {
            "path": observation["workflow_path"],
            "revision": observation["dispatch_revision"],
            "run_id": run["run_id"],
            "run_attempt": run["run_attempt"],
            "url": run.get("url"),
        },
        "revision_evidence": run["revision_evidence"],
        "critical_suite_reports": run["critical_suite_reports"],
        "delivery_evidence": evidence,
    }
    if repair is not None:
        document["repair"] = repair
    content = json.dumps(document, sort_keys=True)
    if len(content.encode()) > 32768:
        raise TaskStoreError("Release provider evidence exceeds the Task document limit")
    return {"name": "release-evidence.json", "media_type": "application/json", "content": content}
