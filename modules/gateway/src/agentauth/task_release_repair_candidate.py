"""Derive a read-only repaired source preview without changing the frozen Task grant."""

import copy
import re

from src.agentauth.github_operations import OperationRefusedError
from src.orchestration.delivery_contract import DeliveryContract


def repair_candidate(*, task, frozen, repository, failure, observation, review, approval_receipt):
    from src.agentauth.task_release_repair_approval import require_repair_approval

    require_repair_approval(task, frozen, repository, review, approval_receipt)
    binding = repository["binding"]
    selected = [
        ref
        for ref in frozen["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == binding["repository_id"]
    ]
    original = selected[0]["record_revision"] if len(selected) == 1 else None
    contract = frozen["pipeline"].get("release_contract")
    run = observation.get("observed_run")
    merged = review.get("merge_revision") if isinstance(review, dict) else None
    checks = review.get("merged_revision_checks") if isinstance(review, dict) else None
    if (
        not frozen["configuration"].get("allow_repair")
        or frozen["configuration"].get("max_repair_attempts", 0) < 1
        or not isinstance(original, str)
        or not isinstance(contract, dict)
        or contract.get("baseline_revision") != original
        or binding.get("source_revision") != original
        or not isinstance(failure, dict)
        or failure.get("binding")
        != {
            "task_id": task["task_id"],
            "invocation_id": task["invocation_id"],
            "grant_digest": task["grant_digest"],
            "source_revision": original,
        }
        or not isinstance(run, dict)
        or run.get("status") != "completed"
        or run.get("conclusion") not in {"failure", "timed_out", "action_required", "startup_failure"}
        or not isinstance(failure.get("diagnostics"), dict)
        or (failure["diagnostics"].get("run_id"), failure["diagnostics"].get("run_attempt")) != (run.get("run_id"), run.get("run_attempt"))
        or not isinstance(review, dict)
        or review.get("status") != "merged_unverified"
        or review.get("approval") != "review_observed_on_head"
        or not isinstance(merged, str)
        or not re.fullmatch(r"[a-f0-9]{40}", merged)
        or merged == original
        or not isinstance(checks, dict)
        or checks.get("revision") != merged
        or checks.get("status") != "passed"
    ):
        raise OperationRefusedError("Repaired release revision is not ready for preflight")
    candidate = copy.deepcopy(frozen)
    source = next(
        ref
        for ref in candidate["configuration"]["sources"]
        if ref["record_type"] == "repository_commit" and ref["record_id"] == binding["repository_id"]
    )
    source["record_revision"] = merged
    candidate["pipeline"]["release_contract"]["baseline_revision"] = merged
    DeliveryContract.model_validate(candidate["pipeline"]["release_contract"])
    return candidate, task["task_id"] + "-repair-1"
