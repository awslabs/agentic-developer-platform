from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import GitHubProvider, ProviderConflictError
from src.agentauth.operations_repair import merge_repair, repair_status
from tests.agentauth.test_github_provider import BRANCH, DEFAULT_HEAD, HEAD, REPOSITORY_ID, Counter, Recorder, _assignment


@pytest.fixture
def provider_data():
    pull = {
        "number": 7,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "mergeable_state": "clean",
        "head": {"sha": HEAD, "ref": BRANCH, "repo": {"id": REPOSITORY_ID}},
        "base": {"sha": DEFAULT_HEAD, "ref": "main", "repo": {"id": REPOSITORY_ID}},
    }
    checks = {"total_count": 1, "check_runs": [{"name": "tests", "head_sha": HEAD, "status": "completed", "conclusion": "success"}]}
    files = [{"filename": "src/service.py"}]
    rec = Recorder(
        overrides={
            "GET /repos/acme/widgets/pulls/7/files": lambda: httpx.Response(200, json=files),
            "GET /repos/acme/widgets/pulls/7": lambda: httpx.Response(200, json=pull),
            f"GET /repos/acme/widgets/commits/{HEAD}/check-runs": lambda: httpx.Response(200, json=checks),
            f"GET /repos/acme/widgets/commits/{HEAD}/status": httpx.Response(200, json={"total_count": 0, "state": "pending"}),
            "PUT /repos/acme/widgets/pulls/7/merge": httpx.Response(200, json={"merged": True, "sha": "d" * 40}),
        }
    )
    return rec, pull, checks, files


def authorization():
    return SimpleNamespace(policy=SimpleNamespace(permits=lambda action: True), workflow_allowlist={"deploy.yml"})


@asynccontextmanager
async def provider(rec):
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(rec.handler)) as client:
        async with GitHubProvider(token="not-a-real-token", assignment=_assignment(), client=client) as gh:
            yield gh


async def test_operations_merges_after_checks_without_reviewer(provider_data):
    rec, _, _, _ = provider_data
    async with provider(rec) as gh:
        result = await merge_repair(gh, SimpleNamespace(pull_number=7, expected_head=HEAD), authorization(), Counter())
    assert result == {"merged": True, "sha": "d" * 40}
    assert [body for method, path, body in rec.requests if method == "PUT"] == [{"sha": HEAD, "merge_method": "merge"}]


@pytest.mark.parametrize("failure", ["failure", "cancelled", "in_progress", "wrong_head", "no_checks", "protected", "base_moved"])
async def test_not_ready_never_merges(provider_data, failure):
    rec, pull, checks, _ = provider_data
    if failure in {"failure", "cancelled"}:
        checks["check_runs"][0]["conclusion"] = failure
    elif failure == "in_progress":
        checks["check_runs"][0]["status"] = failure
    elif failure == "wrong_head":
        checks["check_runs"][0]["head_sha"] = "e" * 40
    elif failure == "no_checks":
        checks.update(total_count=0, check_runs=[])
    elif failure == "protected":
        pull["mergeable_state"] = "blocked"
    else:
        pull["base"]["sha"] = "e" * 40
    async with provider(rec) as gh:
        result = await merge_repair(gh, SimpleNamespace(pull_number=7, expected_head=HEAD), authorization(), Counter())
    assert result["merged"] is False
    assert not any(method == "PUT" for method, _, _ in rec.requests)


async def test_changed_head_and_unlisted_workflow_refused(provider_data):
    rec, _, _, files = provider_data
    async with provider(rec) as gh:
        with pytest.raises(ProviderConflictError):
            await repair_status(gh, 7, expected_head="e" * 40)
        files[:] = [{"filename": ".github/workflows/unrelated.yml"}]
        with pytest.raises(OperationRefusedError):
            await merge_repair(gh, SimpleNamespace(pull_number=7, expected_head=HEAD), authorization(), Counter())
    assert not any(method == "PUT" for method, _, _ in rec.requests)


async def test_response_loss_reconciles_merged_pr_without_second_merge(provider_data):
    rec, pull, _, _ = provider_data
    pull.update(merged=True, merge_commit_sha="d" * 40, state="closed")
    async with provider(rec) as gh:
        result = await merge_repair(gh, SimpleNamespace(pull_number=7, expected_head=HEAD), authorization(), Counter())
    assert result == {"merged": True, "sha": "d" * 40}
    assert not any(method == "PUT" for method, _, _ in rec.requests)


def test_workflow_repairs_stay_in_operations_allowlist_without_global_deploy():
    from src.agentauth.operations_repair import check_paths
    from src.orchestration.execution_policy import Action

    allowed = authorization()
    allowed.policy.permits = lambda action: action in {Action.OPERATE, Action.REPAIR, Action.MERGE}
    check_paths([".github/workflows/deploy.yml", "src/deploy.py"], allowed)
    with pytest.raises(OperationRefusedError):
        check_paths([".github/workflows/other.yml"], allowed)
    with pytest.raises(OperationRefusedError):
        check_paths([".github/actions/new-action/action.yml"], allowed)
    allowed.policy.permits = lambda action: action is Action.OPERATE
    with pytest.raises(OperationRefusedError):
        check_paths([".github/workflows/deploy.yml"], allowed)
