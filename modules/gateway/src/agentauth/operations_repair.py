"""Repair checks for the existing mediated PR path; GitHub remains merge authority."""

from src.orchestration.execution_policy import Action

from .github_operations import OperationRefusedError, escalating_paths
from .github_provider import ProviderConflictError


def check_paths(paths, authorized):
    offending = escalating_paths(paths, policy=authorized.policy)
    # OPERATE already authorizes these named deployment workflows. It does not
    # authorize arbitrary automation or remove a human MERGE gate.
    if offending and not (
        authorized.policy.permits(Action.OPERATE)
        and authorized.policy.permits(Action.MERGE)
        and all(
            path.startswith(".github/workflows/") and path.removeprefix(".github/workflows/") in authorized.workflow_allowlist for path in offending
        )
    ):
        raise OperationRefusedError("repair content requires accepted workflow/merge authority")
    for path in paths:
        if path.startswith(".github/workflows/") and path.removeprefix(".github/workflows/") not in authorized.workflow_allowlist:
            raise OperationRefusedError("repair workflow is outside the accepted allowlist")


async def repair_status(provider, pull_number, *, expected_head=None):
    state = await provider.read_repository()
    pull = await provider._call("GET", f"/repos/{provider.repo}/pulls/{pull_number}")
    provider._require_assigned_pull_request(pull)
    head = pull["head"]["sha"]
    if expected_head is not None and head != expected_head:
        raise ProviderConflictError("repair PR head changed")
    result = {
        "pull_number": pull_number,
        "head": head,
        "base": pull["base"]["sha"],
        "merged": pull.get("merged") is True,
        "merge_sha": pull.get("merge_commit_sha"),
        "ready": False,
        "checks": [],
    }
    if result["merged"]:
        return result
    # Page every check, never infer success from a truncated first page.
    checks = []
    for page in range(1, 11):
        data = await provider._call("GET", f"/repos/{provider.repo}/commits/{head}/check-runs?per_page=100&page={page}&filter=latest")
        runs = data.get("check_runs")
        if not isinstance(runs, list):
            raise OperationRefusedError("repair checks unavailable")
        checks.extend(runs)
        if len(checks) >= data.get("total_count", 1001):
            break
    else:
        raise OperationRefusedError("repair checks exceed observation bound")
    status = await provider._call("GET", f"/repos/{provider.repo}/commits/{head}/status")
    result["checks"] = [{"name": r.get("name"), "status": r.get("status"), "conclusion": r.get("conclusion")} for r in checks]
    result["status"] = status.get("state")
    result["ready"] = bool(
        pull.get("state") == "open"
        and pull.get("draft") is False
        and pull.get("mergeable") is True
        and pull.get("mergeable_state") == "clean"
        and pull["base"]["sha"] == state["default_branch_head"]
        and (checks or status.get("total_count", 0) > 0)
        and all(
            r.get("head_sha") == head and r.get("status") == "completed" and r.get("conclusion") in {"success", "neutral", "skipped"} for r in checks
        )
        and (status.get("total_count") == 0 or status.get("state") == "success")
    )
    return result


async def merge_repair(provider, body, authorized, reauthorize):
    status = await repair_status(provider, body.pull_number, expected_head=body.expected_head)
    if status["merged"]:
        return {"merged": True, "sha": status["merge_sha"]}
    if not status["ready"]:
        return {"merged": False, "reason": "checks_or_branch_not_ready", **status}
    paths = []
    for page in range(1, 7):
        files = await provider._call("GET", f"/repos/{provider.repo}/pulls/{body.pull_number}/files?per_page=100&page={page}")
        if not isinstance(files, list):
            raise OperationRefusedError("repair diff unavailable")
        for entry in files:
            paths.append(entry["filename"])
            if entry.get("previous_filename"):
                paths.append(entry["previous_filename"])
        if len(files) < 100:
            break
    else:
        raise OperationRefusedError("repair diff exceeds bound")
    if not paths:
        raise OperationRefusedError("repair diff is empty")
    check_paths(paths, authorized)

    async def checked():
        await reauthorize()
        fresh = await repair_status(provider, body.pull_number, expected_head=body.expected_head)
        if not fresh["ready"] or fresh["base"] != status["base"]:
            raise ProviderConflictError("repair checks or base changed before merge")

    # GitHub enforces branch protections too. There is no bypass/admin merge.
    return await provider.merge_pull_request(pull_number=body.pull_number, expected_head=body.expected_head, reauthorize=checked, method="merge")
