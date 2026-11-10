"""GitLab issue output and parent discovery preserve exact Product identity."""

import json
from types import SimpleNamespace

import httpx
import pytest

from src.orchestration.gitlab_provider import GitlabFlowClient
from src.orchestration.tracker_provider import GitlabTrackerProvider, TrackerProviderError


@pytest.fixture(params=["issues", "work_items"])
async def tracker(request):
    issue_path = request.param
    bound = SimpleNamespace(org_id="tenant", provider_repository_id=5, provider_instance="https://gitlab.example.test", repo="tenant/product/repo")
    issues = {
        n: dict(
            id=n + 50,
            iid=n,
            project_id=5,
            description="User text" if n == 1 else "ADP parent: 1\nTask",
            web_url=f"https://gitlab.example.test/tenant/product/repo/-/{issue_path}/{n}",
        )
        for n in (1, 2)
    }
    state = SimpleNamespace(issues=issues, links=[issues[2]], writes=[])

    def respond(request):
        path = request.url.path.removeprefix("/api/v4/projects/5")
        if path == "/issues/1/links":
            return httpx.Response(200, json=state.links)
        number = int(path.split("/")[-1])
        if request.method == "PUT":
            state.writes.append(request)
            issues[number].update(json.loads(request.content))
        return httpx.Response(200, json=issues[number])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        state.provider = GitlabTrackerProvider(client=GitlabFlowClient(bound, {"token": "fixture"}, client=client))
        state.args = dict(org_id="tenant", installation_id=None, repo=bound.repo, issue_number=1, repository_id=5)
        yield state


async def test_output_writes_only_bound_issue_and_checks_readback(tracker):
    assert await tracker.provider.read_issue_body(**tracker.args) == "User text"
    await tracker.provider.write_issue_body(**tracker.args, body="User text\nADP progress")
    assert tracker.issues[1]["description"] == "User text\nADP progress"
    assert len(tracker.writes) == 1
    with pytest.raises(TrackerProviderError, match="nonempty"):
        await tracker.provider.write_issue_body(**tracker.args, body="")
    with pytest.raises(TrackerProviderError, match="scope"):
        await tracker.provider.write_issue_body(**{**tracker.args, "repository_id": 6}, body="different project")
    assert len(tracker.writes) == 1


async def test_parentage_requires_native_link_and_explicit_metadata(tracker):
    children = await tracker.provider.read_sub_issues(**tracker.args)
    assert [(child["number"], child["repository"]) for child in children] == [(2, tracker.args["repo"])]
    tracker.issues[2]["description"] = "A related issue, with no parent marker"
    assert await tracker.provider.read_sub_issues(**tracker.args) == []
    tracker.links = [{**tracker.issues[2], "project_id": 6}]
    with pytest.raises(TrackerProviderError, match="within the registered Product"):
        await tracker.provider.read_sub_issues(**tracker.args)


async def test_same_number_different_native_identity_is_refused(tracker):
    tracker.links = [{**tracker.issues[2], "id": 333}]
    with pytest.raises(TrackerProviderError, match="completely"):
        await tracker.provider.read_sub_issues(**tracker.args)


async def test_tracker_rejects_wrong_native_url_before_writing(tracker):
    tracker.issues[1]["web_url"] = "https://gitlab.example.test/tenant/other/repo/-/work_items/1"
    with pytest.raises(TrackerProviderError):
        await tracker.provider.write_issue_body(**tracker.args, body="ADP progress")
    assert tracker.writes == []
