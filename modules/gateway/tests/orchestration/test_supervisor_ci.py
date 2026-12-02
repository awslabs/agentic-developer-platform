from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.orchestration.gitlab_provider import GitlabFlowClient
from src.orchestration.review_cycle import CycleBlockedError
from src.orchestration.supervisor_ci import bounded_ci, github_failures, gitlab_failures


@pytest.fixture
def sample():
    binding = SimpleNamespace(
        provider_instance="https://gitlab.example", provider_repository_id=8, repo="team/nested/product", head_sha="a" * 40, pr_number=15
    )
    change = dict(
        id=17,
        iid=15,
        state="opened",
        project_id=8,
        source_project_id=8,
        target_project_id=8,
        sha=binding.head_sha,
        source_branch="issue",
        target_branch="main",
        web_url="https://gitlab.example/team/nested/product/-/merge_requests/15",
        head_pipeline={"id": 100},
    )
    pipeline = dict(id=100, project_id=8, sha=binding.head_sha, status="failed")
    jobs = [
        dict(id=200 + n, name="test", status="failed", allow_failure=False, pipeline={"id": 100}, commit={"id": binding.head_sha}) for n in range(4)
    ]
    return SimpleNamespace(binding=binding, change=change, pipeline=pipeline, jobs=jobs, reads=[], log=b"FAILED tests/test_profile.py: expected 200")


def handler(sample):
    def respond(request):
        assert request.method == "GET"
        assert request.url.host == "gitlab.example"
        sample.reads.append(request.url.path)
        path = request.url.path.removeprefix("/api/v4/projects/8")
        if path == "/merge_requests/15":
            return httpx.Response(200, json=sample.change)
        if path == "/pipelines/100":
            return httpx.Response(200, json=sample.pipeline)
        if path == "/pipelines/100/jobs":
            return httpx.Response(200, json=sample.jobs)
        if path.endswith("/trace"):
            return httpx.Response(getattr(sample, "log_status", 200), content=sample.log)
        raise AssertionError(path)

    return respond


async def inspect(sample):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(sample))) as client:
        api = GitlabFlowClient(sample.binding, {"token": "fixture-credential"}, client=client)
        return await gitlab_failures(api, sample.binding, deepcopy(sample.change))


async def test_failed_jobs_are_correlated_bounded_and_redacted(sample):
    sample.log = (
        b"setup\n" * 60000 + b"FAILED tests/test_profile.py: expected 200\n"
        b"PRIVATE-TOKEN: fixture-credential\npassword=hunter-test\nglpat-abcdef12345678\n"
        b"https://gitlab-ci-token:super-private-value@gitlab.example/team\n" + b"cleanup\n" * 1000
    )
    result = await inspect(sample)
    assert result["status"] == "observed" and result["pipeline_id"] == 100
    assert len(result["failed_jobs"]) == 3 and result["omitted_failed_jobs"] == 1
    for job in result["failed_jobs"]:
        assert "FAILED tests/test_profile.py: expected 200" in job["details"]
        assert len(job["details"]) <= 1700 and job["truncated"]
        for secret in ("fixture-credential", "hunter-test", "glpat-abcdef12345678", "super-private-value"):
            assert secret not in job["details"]
    assert not any("/203/trace" in path for path in sample.reads)


@pytest.mark.parametrize("field", ["project", "pipeline_sha", "job_pipeline", "job_sha"])
async def test_identity_mismatch_never_reads_logs(sample, field):
    if field == "project":
        sample.pipeline["project_id"] = 9
    elif field == "pipeline_sha":
        sample.pipeline["sha"] = "b" * 40
    elif field == "job_pipeline":
        sample.jobs[0]["pipeline"]["id"] = 99
    else:
        sample.jobs[0]["commit"]["id"] = "b" * 40
    with pytest.raises(CycleBlockedError):
        await inspect(sample)
    assert not any(path.endswith("/trace") for path in sample.reads)


async def test_stale_binding_never_reads_provider(sample):
    sample.binding.head_sha = "b" * 40
    assert (await inspect(sample))["reason"] == "binding_head_changed"
    assert sample.reads == []


@pytest.mark.parametrize(
    "status,log,reason",
    [
        (403, b"sensitive-denial", "gitlab_access_denied"),
        (200, b"x" * (2 * 1024 * 1024 + 1), "gitlab_provider_response_limit"),
        (302, b"", "gitlab_provider_unavailable"),
    ],
)
async def test_unavailable_logs_are_explicit_and_never_return_body(sample, status, log, reason):
    sample.log_status, sample.log = status, log
    result = await inspect(sample)
    assert all(j["reason"] == reason and "details" not in j for j in result["failed_jobs"])


async def test_head_change_discards_collected_evidence(sample):
    change = deepcopy(sample.change)
    sample.change["sha"] = "b" * 40
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler(sample))) as client:
        api = GitlabFlowClient(sample.binding, {"token": "fixture-credential"}, client=client)
        result = await gitlab_failures(api, sample.binding, change)
    assert result == dict(status="unavailable", reason="pipeline_changed_during_inspection")


async def test_retried_jobs_discard_old_failure(sample):
    api = SimpleNamespace(
        pipeline=AsyncMock(return_value=sample.pipeline),
        jobs=AsyncMock(side_effect=[sample.jobs, []]),
        job_trace=AsyncMock(return_value={"details": "FAILED"}),
        merge_request=AsyncMock(return_value=sample.change),
    )
    assert (await gitlab_failures(api, sample.binding, sample.change))["reason"] == "jobs_changed_during_inspection"


async def test_green_pipeline_has_no_log_reads(sample):
    for job in sample.jobs:
        job["status"] = "success"
    result = await inspect(sample)
    assert result["failed_jobs"] == []
    assert not any(path.endswith("/trace") for path in sample.reads)


async def test_cancellation_is_not_hidden():
    import asyncio

    async def cancelled():
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await bounded_ci(cancelled())


async def test_github_uses_shared_correlated_log_reader(sample, monkeypatch):
    check = dict(id=7, head_sha=sample.binding.head_sha, name="tests", conclusion="failure", status="completed")
    reader = AsyncMock(return_value=dict(details="FAILED pytest", details_source="job_log"))
    monkeypatch.setattr("src.orchestration.supervisor_ci.failure_details", reader)
    api = SimpleNamespace(
        token=AsyncMock(return_value="scoped-fixture"),
        request=AsyncMock(
            side_effect=[httpx.Response(200, json={"head": {"sha": sample.binding.head_sha}}), httpx.Response(200, json={"check_runs": [check]})]
        ),
    )
    result = await github_failures(api, sample.binding, sample.binding.head_sha, [check])
    assert result["failed_jobs"][0]["details"] == "FAILED pytest"
    assert reader.call_args.args[1:] == (sample.binding.repo, check, sample.binding.head_sha)


async def test_github_stale_binding_never_mints_token(sample):
    api = SimpleNamespace(token=AsyncMock())
    assert (await github_failures(api, sample.binding, "b" * 40, []))["reason"] == "binding_head_changed"
    api.token.assert_not_called()
