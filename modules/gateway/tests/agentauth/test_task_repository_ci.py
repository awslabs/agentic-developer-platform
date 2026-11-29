"""PR-only CI uses native evidence and never sends a provider mutation."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.agentauth import task_repository_ci as ci
from src.agentauth.task_repository_publication import task_publication_branch
from tests.orchestration.test_gitlab_merge import BASE, HEAD, INSTANCE, REPO
from tests.orchestration.test_gitlab_merge import remote as remote_fixture
from tests.orchestration.test_merge_evidence import provider_data, transport

remote = remote_fixture
TASK = "tsk_12345678-1234-4234-8234-123456789abc"


@pytest.fixture
def gitlab(remote, monkeypatch):
    remote.mr["source_branch"] = task_publication_branch(TASK)
    authority = AsyncMock()

    @asynccontextmanager
    async def client(**kwargs):
        await kwargs["reauthorize"]()
        yield remote.api

    monkeypatch.setattr(ci, "merge_client", client)
    return dict(
        db=None,
        tenant="tenant",
        task_id=TASK,
        authorize=authority,
        frozen={"binding": {"provider": "gitlab", "provider_instance": INSTANCE, "repository": REPO, "repository_id": "27", "base_branch": "main"}},
        publication={"provider": "gitlab", "url": f"{INSTANCE}/{REPO}/-/merge_requests/9", "number": 9, "head_revision": HEAD},
    )


@pytest.mark.parametrize("status,expected", [("success", "passed"), ("running", "pending"), ("failed", "blocked")])
async def test_gitlab_current_head_pipeline_without_merge(remote, gitlab, status, expected):
    remote.pipeline["status"] = status
    remote.jobs[0]["status"] = status
    result = await ci.observe(**gitlab)
    assert result["state"] == expected and result["head_revision"] == HEAD
    assert remote.requests and all(r.method == "GET" for r in remote.requests)
    gitlab["authorize"].assert_awaited()


@pytest.mark.parametrize("change", ["head", "target", "branch", "closed", "race", "url", "stale_pipeline", "unavailable"])
async def test_gitlab_changed_or_missing_evidence_never_claims_success(remote, gitlab, change):
    if change == "head":
        remote.mr["sha"] = BASE
    elif change == "target":
        remote.mr["target_branch"] = "other"
    elif change == "branch":
        remote.mr["source_branch"] = "other"
    elif change == "closed":
        remote.mr["state"] = "closed"
    elif change == "race":
        remote.move_on_recheck = True
    elif change == "url":
        gitlab["publication"]["url"] = "https://example.test/other"
    elif change == "stale_pipeline":
        remote.mr["head_pipeline"]["sha"] = BASE
    else:
        remote.status = 503
    result = await ci.observe(**gitlab)
    assert result["state"] != "passed"
    assert all(r.method == "GET" for r in remote.requests)


async def test_lost_owner_is_not_masked_as_ci_failure(remote, gitlab):
    gitlab["authorize"].side_effect = HTTPException(404)
    with pytest.raises(HTTPException) as error:
        await ci.observe(**gitlab)
    assert error.value.status_code == 404 and remote.requests == []


@pytest.mark.parametrize("change,expected", [(None, "passed"), ("failed", "blocked"), ("pending", "pending"), ("head", "blocked")])
async def test_github_read_token_and_native_checks_without_merge(monkeypatch, change, expected):
    data, reads = provider_data(), []
    head = data["pr"]["head"]["sha"]
    data["pr"]["head"].update(ref=task_publication_branch(TASK), repo={"id": 42})
    if change == "head":
        data["pr"]["head"]["sha"] = "f" * 40
    elif change in {"failed", "pending"}:
        check = data["checks"]["check_runs"][0]
        check.update(status="in_progress" if change == "pending" else "completed", conclusion=None if change == "pending" else "failure")
    token = AsyncMock(return_value="scoped-test-token")
    monkeypatch.setattr(ci, "installation_token", token)
    monkeypatch.setattr(ci, "authorize_source_connection", AsyncMock(return_value=123))
    native = transport(data, reads)

    def respond(request):
        assert request.method == "GET" or request.method == "POST" and request.url.path == "/graphql" and b"mutation" not in request.content
        return native.handle_request(request)

    async with httpx.AsyncClient(
        base_url="https://api.github.com", headers={"Authorization": "Bearer scoped-test-token"}, transport=httpx.MockTransport(respond)
    ) as client:
        result = await ci.observe(
            db=None,
            tenant="tenant",
            task_id=TASK,
            authorize=AsyncMock(),
            provider_client=client,
            frozen={"binding": {"provider": "github", "repository": "acme/app", "repository_id": "42", "base_branch": "main"}},
            publication={"provider": "github", "url": "https://github.com/acme/app/pull/12", "number": 12, "head_revision": head},
        )
    assert result["state"] == expected
    assert token.call_args.kwargs["permissions"] == {**ci.READ_PERMISSIONS, "actions": "read"}
    assert set(token.call_args.kwargs["permissions"].values()) == {"read"}


@pytest.mark.parametrize("status,expected", [("success", "passed"), ("failed", "blocked")])
async def test_ci_repair_observes_same_mr_from_new_task(remote, gitlab, status, expected):
    from tests.agentauth.test_task_repository_ci_repair import CHILD, repaired_publication

    gitlab["publication"] = repaired_publication(gitlab["frozen"], TASK, gitlab["publication"])
    gitlab["task_id"] = CHILD
    remote.pipeline["status"] = remote.jobs[0]["status"] = status
    result = await ci.observe(**gitlab)
    assert result["state"] == expected and result["head_revision"] == HEAD
    assert remote.requests and all(r.method == "GET" for r in remote.requests)
