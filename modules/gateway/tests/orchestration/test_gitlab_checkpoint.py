"""GitLab recovery preserves the dispatched branch and reconciles lost replies."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.orchestration.gitlab_provider import GitlabFlowClient
from src.orchestration.recovery_checkpoint import gitlab_checkpoint_pr, provider_checkpoint
from src.orchestration.review_cycle import CycleBlockedError

HEAD = "a" * 40


@pytest.fixture
def checkpoint(monkeypatch):
    target = SimpleNamespace(
        org_id="org",
        installation_id=None,
        repo="tenant/product/repo",
        issue=3,
        run_id="run-id-current",
        provider="gitlab",
        provider_instance="https://gitlab.example.test",
        provider_repository_id=5,
    )
    branch = "agent/codex-issue-3-run-id-c"
    mr = dict(iid=9, sha=HEAD, source_branch=branch, target_branch="main", state="opened")
    api = SimpleNamespace(
        get=AsyncMock(return_value={"id": 5, "default_branch": "main"}),
        pages=AsyncMock(return_value=[]),
        request=AsyncMock(return_value=({"iid": 9}, {})),
        merge_request=AsyncMock(return_value=mr),
    )
    monkeypatch.setattr(GitlabFlowClient, "for_binding", AsyncMock(return_value=api))
    return target, api, dict(branch=branch, head_sha=HEAD, provider_repository_id=5)


async def test_checkpoint_reads_only_the_original_attempt_branch(checkpoint):
    target, api, expected = checkpoint
    api.get.return_value = {"name": expected["branch"], "commit": {"id": HEAD}}
    value = await provider_checkpoint(org_id="org", installation_id=None, repo=target.repo, issue=3, binding=target)
    assert value["head_sha"] == HEAD and value["provider_instance"] == target.provider_instance
    api.get.assert_awaited_once_with("/repository/branches/agent%2Fcodex-issue-3-run-id-c")
    api.get.return_value["name"] = "other-attempt"
    with pytest.raises(CycleBlockedError, match="checkpoint_unverified"):
        await provider_checkpoint(org_id="org", installation_id=None, repo=target.repo, issue=3, binding=target)


async def test_retry_discovers_existing_mr_without_duplicate_write(checkpoint):
    target, api, expected = checkpoint
    authorize = AsyncMock()
    assert await gitlab_checkpoint_pr(target, expected, "Finish feature", "intent", authorize) == {"number": 9}
    authorize.assert_awaited_once()
    assert api.request.call_args.kwargs["body"]["title"].startswith("Draft:")
    api.pages.return_value = [{"iid": 9}]
    api.request.reset_mock()
    assert await gitlab_checkpoint_pr(target, expected, "Finish feature", "intent", authorize) == {"number": 9}
    api.request.assert_not_awaited()


async def test_revoked_recovery_cannot_create_an_mr(checkpoint):
    target, api, expected = checkpoint
    with pytest.raises(CycleBlockedError, match="revoked"):
        await gitlab_checkpoint_pr(target, expected, "Feature", "intent", AsyncMock(side_effect=CycleBlockedError("revoked")))
    api.request.assert_not_awaited()


async def test_changed_head_cannot_be_bound_as_recovered_work(checkpoint):
    target, api, expected = checkpoint
    api.pages.return_value = [{"iid": 9}]
    api.merge_request.return_value["sha"] = "b" * 40
    with pytest.raises(CycleBlockedError, match="head_changed"):
        await gitlab_checkpoint_pr(target, expected, "Feature", "intent", AsyncMock())
