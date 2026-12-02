"""The existing GitLab CI observer gates the same Task's journaled merge."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from src.agentauth import task_gitlab_merge as merge
from src.agentauth.task_repository_publication import task_publication_branch
from tests.orchestration.test_gitlab_merge import BASE, HEAD, INSTANCE, MERGE, REPO
from tests.orchestration.test_gitlab_merge import remote as remote_fixture

remote = remote_fixture

TASK = "tsk_12345678-1234-4234-8234-123456789abc"


@pytest.fixture
def plan(remote, monkeypatch):
    remote.mr["source_branch"] = task_publication_branch(TASK)
    remote.api.authorize = AsyncMock()

    @asynccontextmanager
    async def client(**kwargs):
        await kwargs["reauthorize"]()
        yield remote.api

    monkeypatch.setattr(merge, "merge_client", client)
    return {
        "task_id": TASK,
        "repository": {
            "binding": {"provider": "gitlab", "provider_instance": INSTANCE, "repository": REPO, "repository_id": "27", "base_branch": "main"}
        },
        "publication": {"provider": "gitlab", "url": f"{INSTANCE}/{REPO}/-/merge_requests/9", "number": 9, "head_revision": HEAD},
    }


async def advance(remote, plan, **kwargs):
    async def record(status, **_):
        return status

    return await merge.advance(
        db=None,
        tenant="tenant",
        plan=plan,
        attempted=False,
        prior=None,
        authorize=AsyncMock(),
        claim=AsyncMock(return_value=True),
        record=record,
        **kwargs,
    )


async def test_passing_ci_claims_once_before_exact_head_merge(remote, plan):
    result = await advance(remote, plan)
    writes = [r for r in remote.requests if r.method == "PUT"]
    assert len(writes) == 1
    assert json.loads(writes[0].content) == {"sha": HEAD, "squash": False, "auto_merge": False, "should_remove_source_branch": False}
    # Fixture's subsequent read still says opened: never invent merge success.
    assert result["state"] == "outcome_unknown"
    assert result["ci"]["state"] == "passed"


@pytest.mark.parametrize("change", ["failed_ci", "old_pipeline", "approval", "head", "target"])
async def test_native_checks_and_assignment_changes_block_merge(remote, plan, change):
    if change == "failed_ci":
        remote.jobs[0]["status"] = "failed"
    elif change == "old_pipeline":
        remote.mr["head_pipeline"]["sha"] = BASE
    elif change == "approval":
        remote.mr["detailed_merge_status"] = "not_approved"
    elif change == "head":
        remote.mr["sha"] = BASE
    else:
        remote.mr["target_branch"] = "other"
    result = await advance(remote, plan)
    assert result["state"] != "merged"
    assert all(r.method == "GET" for r in remote.requests)


async def test_existing_merge_is_read_back_without_another_write(remote, plan):
    remote.mr.update(state="merged", merge_commit_sha=MERGE)
    result = await advance(remote, plan)
    assert result["state"] == "merged" and result["merge_commit"] == MERGE
    assert all(r.method == "GET" for r in remote.requests)


@pytest.mark.parametrize("failed", [False, True])
async def test_ci_repair_keeps_original_mr_and_checks(remote, plan, failed):
    from tests.agentauth.test_task_repository_ci_repair import CHILD, repaired_publication

    plan["publication"] = repaired_publication(plan["repository"], TASK, plan["publication"])
    plan["task_id"] = CHILD
    if failed:
        remote.jobs[0]["status"] = "failed"
    result = await advance(remote, plan)
    writes = [r for r in remote.requests if r.method == "PUT"]
    assert len(writes) == (0 if failed else 1)
    if not failed:
        assert json.loads(writes[0].content)["sha"] == HEAD
        assert result["ci"]["state"] == "passed"
    else:
        assert result["state"] == "blocked"
