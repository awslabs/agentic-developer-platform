"""Only canonical explicit absence and complete state=all search admit a successor."""

import json
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest

from src.agentauth import task_publication_visibility as module
from src.agentauth.task_repository_publication import task_publication_branch

TASK = "tsk_10000000-0000-4000-8000-000000000001"
FROZEN = {
    "alias": "source",
    "binding": {
        "provider": "github",
        "repository": "example/project",
        "repository_id": "123",
        "connection_id": "installation:1234",
        "base_branch": "repair-base",
        "source_revision": "a" * 40,
        "path_prefixes": ["src"],
    },
}
BRANCH = task_publication_branch(TASK)


def next_link(page, relation="next"):
    return (
        "<https://api.github.com/repos/example/project/pulls?"
        + urlencode({"head": "example:" + BRANCH, "state": "all", "per_page": "100", "page": str(page)})
        + '>; rel="'
        + relation
        + '"'
    )


@pytest.fixture
def observer(monkeypatch):
    auth = AsyncMock(return_value=1234)
    token = AsyncMock(return_value="fixture-read-token")
    owner = AsyncMock()
    monkeypatch.setattr(module, "authorize_source_connection", auth)
    monkeypatch.setattr(module, "installation_token", token)
    calls = []

    def handle(request):
        calls.append(request)
        assert request.method == "GET" and request.url.host == "api.github.com"
        if request.url.path.endswith("/git/ref/heads/" + BRANCH):
            return httpx.Response(404, json={"message": "Not Found"})
        if "/git/ref/heads/" in request.url.path:
            return httpx.Response(200, json={"ref": "refs/heads/repair-base", "object": {"type": "commit", "sha": "a" * 40}})
        if request.url.path.endswith("/pulls"):
            assert request.url.params["head"] == "example:" + BRANCH
            assert request.url.params["state"] == "all"
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"id": 123, "full_name": "example/project"})

    async def observe(custom=None):
        async with httpx.AsyncClient(transport=httpx.MockTransport(custom or handle)) as client:
            return await module.observe_stopped_publication(
                db=object(), tenant="fixture", task_id=TASK, frozen=FROZEN, reauthorize=owner, provider_client=client
            )

    return observe, handle, auth, token, owner, calls


@pytest.mark.asyncio
async def test_read_only_token_and_fresh_authority_for_every_get(observer):
    observe, _, auth, token, owner, calls = observer
    result = await observe()
    module.validate_visibility(result, task_id=TASK, frozen=FROZEN)
    assert len(calls) == 7 and auth.await_count == owner.await_count == 9
    assert token.call_args.kwargs["permissions"] == {"contents": "read", "pull_requests": "read", "metadata": "read"}
    assert result["branch_http_status"] == 404 and result["pull_request_state"] == "all"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "branch_null",
        "branch_object",
        "branch_visible",
        "branch_403",
        "branch_202",
        "branch_500",
        "branch_redirect",
        "repo_null",
        "repo_wrong_id",
        "repo_wrong_name",
        "base_moved",
        "base_not_commit",
        "closed_pr",
        "merged_pr",
        "fork_pr",
        "pulls_null",
        "timeout",
        "bad_link",
        "duplicate_next",
        "duplicate_rel",
        "foreign_link",
        "wrong_query",
        "skipped_page",
        "missing_next",
        "too_many_pages",
    ],
)
async def test_ambiguous_or_visible_publication_never_means_absent(observer, fault):
    observe, baseline, *_ = observer

    def handle(request):
        path = request.url.path
        if path.endswith("/git/ref/heads/" + BRANCH) and fault.startswith("branch_"):
            cases = {
                "branch_null": (200, None),
                "branch_object": (200, {}),
                "branch_visible": (200, {"ref": "refs/heads/" + BRANCH}),
                "branch_403": (403, {}),
                "branch_202": (202, {}),
                "branch_500": (500, {}),
                "branch_redirect": (302, {}),
            }
            status, value = cases[fault]
            return httpx.Response(status, content=json.dumps(value).encode())
        if path == "/repos/example/project" and fault.startswith("repo_"):
            value = {
                "repo_null": None,
                "repo_wrong_id": {"id": 999, "full_name": "example/project"},
                "repo_wrong_name": {"id": 123, "full_name": "foreign/project"},
            }[fault]
            return httpx.Response(200, content=json.dumps(value).encode())
        if path.endswith("/git/ref/heads/repair-base") and fault.startswith("base_"):
            return httpx.Response(
                200,
                json={
                    "ref": "refs/heads/repair-base",
                    "object": {"type": "tag" if fault == "base_not_commit" else "commit", "sha": "e" * 40 if fault == "base_moved" else "a" * 40},
                },
            )
        if path.endswith("/pulls"):
            if fault in {"closed_pr", "merged_pr", "fork_pr"}:
                return httpx.Response(
                    200, json=[{"state": "closed", "merged": fault == "merged_pr", "head": {"repo": {"id": 999 if fault == "fork_pr" else 123}}}]
                )
            if fault == "pulls_null":
                return httpx.Response(200, content=b"null")
            if fault == "timeout":
                raise httpx.ReadTimeout("unknown")
            headers = {
                "bad_link": "not a link",
                "duplicate_next": next_link(3) + ", " + next_link(2),
                "duplicate_rel": next_link(2) + '; rel="prev"',
                "foreign_link": next_link(2).replace("api.github.com", "foreign.invalid"),
                "wrong_query": next_link(2).replace("state=all", "state=open"),
                "skipped_page": next_link(3),
                "missing_next": next_link(2, "last"),
                "too_many_pages": next_link(33),
            }
            if fault in headers:
                return httpx.Response(200, json=[], headers={"Link": headers[fault]})
        return baseline(request)

    with pytest.raises((ValueError, module.OperationRefusedError, httpx.ReadTimeout)):
        await observe(handle)


@pytest.mark.asyncio
async def test_all_pages_and_final_repository_rechecks_are_required(observer):
    observe, baseline, _, _, _, calls = observer

    def handle(request):
        if request.url.path.endswith("/pulls") and request.url.params["page"] == "1":
            return httpx.Response(200, json=[], headers={"Link": next_link(2) + ", " + next_link(2, "last")})
        return baseline(request)

    result = await observe(handle)
    assert result["pages"] == 2
    assert len([request for request in calls if request.url.path == "/repos/example/project"]) == 2


@pytest.mark.asyncio
async def test_current_owner_revocation_blocks_observation(observer):
    observe, _, _, _, owner, calls = observer
    owner.side_effect = [None, None, ValueError("revoked")]
    with pytest.raises(ValueError, match="revoked"):
        await observe()
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("pull_request_count", False), ("pagination_complete", 1), ("branch_http_status", "404"), ("pages", True)])
async def test_corrupt_audit_primitives_are_not_provider_observations(observer, field, value):
    result = await observer[0]()
    result[field] = value
    with pytest.raises(ValueError):
        module.validate_visibility(result, task_id=TASK, frozen=FROZEN)
