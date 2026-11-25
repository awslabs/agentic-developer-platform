"""GitLab evidence must name this MR, its current head, and real native CI."""

from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.orchestration.gitlab_merge import GitlabMergeObserver, perform_gitlab
from src.orchestration.gitlab_provider import GitlabFlowClient
from src.orchestration.merge_evidence import EligibilityReason, EligibilityState, EvidenceUnavailableError, evaluate_observation
from src.orchestration.merge_provider import MergeState
from src.orchestration.pr_identity import PrIdentityError, resolve_head_check_runs, resolve_pr_identity
from src.orchestration.review_cycle import CycleBlockedError

HEAD, BASE, MERGE = "a" * 40, "b" * 40, "c" * 40
INSTANCE = "https://gitlab.example.test"
REPO = "acme/product/service"


@pytest.fixture
async def remote(monkeypatch):
    binding = SimpleNamespace(
        provider="gitlab",
        provider_instance=INSTANCE,
        provider_repository_id=27,
        provider_pr_node_id="345",
        installation_id=None,
        repo=REPO,
        pr_number=9,
        org_id="org-a",
        flow_id="flow-a",
    )
    mr = dict(
        id=345,
        iid=9,
        project_id=27,
        source_project_id=27,
        target_project_id=27,
        sha=HEAD,
        state="opened",
        author={"id": 55},
        draft=False,
        source_branch="agent/issue-7",
        target_branch="main",
        detailed_merge_status="mergeable",
        blocking_discussions_resolved=True,
        web_url=f"{INSTANCE}/{REPO}/-/merge_requests/9",
        head_pipeline={"id": 123, "sha": HEAD},
    )
    project = dict(
        id=27,
        path_with_namespace=REPO,
        only_allow_merge_if_pipeline_succeeds=True,
        only_allow_merge_if_all_discussions_are_resolved=True,
        merge_method="merge",
        squash_option="default_off",
        auto_devops_enabled=False,
        ci_config_path=None,
    )
    pipeline = dict(id=123, sha=HEAD, project_id=27, status="success")
    job = dict(id=234, name="test", status="success", allow_failure=False, pipeline={"id": 123}, commit={"id": HEAD})
    state = SimpleNamespace(
        binding=binding,
        mr=mr,
        project=project,
        pipeline=pipeline,
        jobs=[job],
        pipelines=[deepcopy(pipeline)],
        note={},
        status=200,
        requests=[],
        move_on_recheck=False,
        ci_config=None,
    )
    reads = 0

    def respond(request):
        nonlocal reads
        state.requests.append(request)
        if state.status != 200:
            return httpx.Response(state.status, json={"error": "private diagnostic"})
        path = request.url.path.removeprefix("/api/v4/projects/27")
        if request.method == "PUT":
            return httpx.Response(200, json={**state.mr, "state": "merged", "merge_commit_sha": MERGE})
        if path == "/merge_requests/9":
            reads += 1
            value = {**state.mr, "sha": BASE} if state.move_on_recheck and reads > 1 else state.mr
        elif path == "/repository/files/.gitlab-ci.yml":
            value = state.ci_config
            if value is None:
                return httpx.Response(404, json={"message": "not found"})
            value = {**value, "ref": request.url.params["ref"]}
        else:
            value = {
                "/": state.project,
                "/repository/branches/main": {"name": "main", "protected": True, "commit": {"id": BASE}},
                "/merge_requests/9/pipelines": state.pipelines,
                "/pipelines/123": state.pipeline,
                "/pipelines/123/jobs": state.jobs,
                "/merge_requests/9/notes/77": state.note,
            }[path]
        return httpx.Response(200, json=value)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        api = GitlabFlowClient(binding, {"token": "fixture-only"}, client=client)
        monkeypatch.setattr(GitlabFlowClient, "for_binding", AsyncMock(return_value=api))

        @asynccontextmanager
        async def owner(binding, *, client=None, reauthorize=None):
            if reauthorize:
                await reauthorize()
            yield api

        monkeypatch.setattr("src.orchestration.gitlab_merge.owner_client", owner)
        state.api, state.client = api, client
        yield state


async def test_current_pipeline_and_job_are_native_evidence(remote):
    observer = GitlabMergeObserver(remote.api)
    observation = await observer.observe(remote.binding)
    assert evaluate_observation(observation).state is EligibilityState.ELIGIBLE
    assert [(c.source, c.provider_id) for c in observation.checks] == [("gitlab_pipeline", 123), ("gitlab_job", 234)]
    assert all(s.payload_sha256 and s.url.startswith(INSTANCE) for s in observation.sources)
    assert not observer.evidence(observation).review_approved  # No fabricated GitLab approval from a note/status.


@pytest.mark.parametrize(
    "change,reason",
    [
        ("old_head", EligibilityReason.REQUIRED_CHECK_PENDING),
        ("failed", EligibilityReason.REQUIRED_CHECK_FAILED),
        ("manual", EligibilityReason.REQUIRED_CHECK_PENDING),
        ("discussion", EligibilityReason.PROVIDER_BLOCKED),
        ("approval", EligibilityReason.REVIEW_REQUIRED),
        ("unknown_rule", EligibilityReason.PROVIDER_BLOCKED),
        ("conflict", EligibilityReason.CONFLICT),
    ],
)
async def test_incomplete_or_blocking_gitlab_state_never_passes(remote, change, reason):
    if change == "old_head":
        remote.mr["head_pipeline"]["sha"] = BASE
        remote.pipelines[0]["sha"] = BASE
    elif change in {"failed", "manual"}:
        remote.jobs[0]["status"] = change
    elif change == "discussion":
        remote.mr["blocking_discussions_resolved"] = False
    else:
        remote.mr["detailed_merge_status"] = {"approval": "not_approved", "unknown_rule": "new_native_rule", "conflict": "conflict"}[change]
    result = evaluate_observation(await GitlabMergeObserver(remote.api).observe(remote.binding))
    assert result.state is not EligibilityState.ELIGIBLE
    assert reason in result.reasons


async def test_allowed_failure_and_optional_manual_respect_native_policy(remote):
    remote.jobs[0].update(status="manual", allow_failure=True)
    assert evaluate_observation(await GitlabMergeObserver(remote.api).observe(remote.binding)).state is EligibilityState.ELIGIBLE


@pytest.mark.parametrize("change", ["project", "job_head", "job_pipeline", "mr_id", "head_moves"])
async def test_identity_changes_refuse_observation(remote, change):
    if change == "project":
        remote.pipeline["project_id"] = 28
    elif change == "job_head":
        remote.jobs[0]["commit"]["id"] = BASE
    elif change == "job_pipeline":
        remote.jobs[0]["pipeline"]["id"] = 124
    elif change == "mr_id":
        remote.mr["id"] = 346
    else:
        remote.move_on_recheck = True
    with pytest.raises(EvidenceUnavailableError):
        await GitlabMergeObserver(remote.api).observe(remote.binding)


async def test_gitlab_identity_and_review_references_are_head_scoped(remote):
    identity = await resolve_pr_identity(org_id="org-a", installation_id=None, repo=REPO, pr_number=9, binding=remote.binding)
    assert (identity.provider, identity.provider_instance, identity.provider_pr_node_id) == ("gitlab", INSTANCE, "345")
    refs = await resolve_head_check_runs(org_id="org-a", installation_id=None, repo=REPO, head_sha=HEAD, binding=remote.binding)
    assert refs == {"gitlab-pipeline:123", "gitlab-job:234"}
    assert await resolve_head_check_runs(org_id="org-a", installation_id=None, repo=REPO, head_sha=BASE, binding=remote.binding) == set()


async def test_provider_errors_and_cross_tenant_identity_are_redacted(remote):
    remote.status = 403
    with pytest.raises(PrIdentityError, match="^Merge-request identity could not be verified.$"):
        await resolve_pr_identity(org_id="org-a", installation_id=None, repo=REPO, pr_number=9, binding=remote.binding)
    remote.requests.clear()
    with pytest.raises(PrIdentityError):
        await resolve_pr_identity(org_id="org-other", installation_id=None, repo=REPO, pr_number=9, binding=remote.binding)
    assert not remote.requests


async def test_merge_uses_expected_head_native_policy_and_reauthorization(remote):
    state = MergeState(HEAD, BASE, "agent/issue-7", "main", False, True, None, None, None, datetime.now(UTC).isoformat())
    authorize = AsyncMock()
    result = await perform_gitlab(remote.binding, state, method="squash", reauthorize=authorize)
    authorize.assert_awaited_once()
    assert result == {"merged": True, "sha": MERGE}
    import json

    writes = [r for r in remote.requests if r.method == "PUT"]
    assert len(writes) == 1
    assert json.loads(writes[0].content) == {"sha": HEAD, "squash": True, "auto_merge": False}


async def test_revoked_or_moved_merge_never_writes(remote):
    state = MergeState(HEAD, BASE, "agent/issue-7", "main", False, True, None, None, None, datetime.now(UTC).isoformat())
    with pytest.raises(CycleBlockedError):
        await perform_gitlab(remote.binding, state, method="merge", reauthorize=AsyncMock(side_effect=CycleBlockedError("revoked")))
    with pytest.raises(CycleBlockedError):
        await perform_gitlab(remote.binding, replace(state, head_sha=BASE), method="merge", reauthorize=AsyncMock())
    assert not [r for r in remote.requests if r.method == "PUT"]


@pytest.mark.parametrize("mutation", [None, "author", "marker", "note_id", "system", "reference"])
async def test_engine_review_publication_is_independently_read(remote, monkeypatch, mutation):
    import hashlib
    import json

    from src.orchestration import gitlab_provider
    from src.orchestration.review_evidence import ReviewEvidenceError

    marker = hashlib.sha256(json.dumps(["review-run", HEAD, "approve"], separators=(",", ":")).encode()).hexdigest()
    remote.note = {"id": 77, "system": False, "author": {"id": 55}, "body": f"<!-- adp-flow-review:{marker} -->"}
    monkeypatch.setattr(
        gitlab_provider,
        "root_bindings",
        lambda: [SimpleNamespace(source="gitlab", tenant_id="org-a", instance=INSTANCE, project_id=27, agent_user_id=55)],
    )
    result = SimpleNamespace(
        publication=SimpleNamespace(outcome=SimpleNamespace(value="engine-recorded"), reference="gitlab-note:9:77"),
        lineage=SimpleNamespace(reviewer_run_id="review-run"),
        subject=SimpleNamespace(reviewed_head_sha=HEAD),
        verdict=SimpleNamespace(value="approve"),
    )
    if mutation == "author":
        remote.note["author"]["id"] = 66
    elif mutation == "marker":
        remote.note["body"] = "an approving comment with no run/head binding"
    elif mutation == "note_id":
        remote.note["id"] = 78
    elif mutation == "system":
        remote.note["system"] = True
    elif mutation == "reference":
        result.publication.reference = "gitlab-note:10:77"
    if mutation:
        with pytest.raises(ReviewEvidenceError):
            await gitlab_provider.verify_review_publication(remote.binding, result)
    else:
        await gitlab_provider.verify_review_publication(remote.binding, result)


@pytest.mark.parametrize("configured", [False, True])
async def test_missing_pipeline_checks_configuration_even_without_project_gate(remote, configured):
    remote.project["only_allow_merge_if_pipeline_succeeds"] = False
    remote.mr["head_pipeline"] = None
    remote.pipelines.clear()
    remote.ci_config = {"file_path": ".gitlab-ci.yml"} if configured else None
    result = evaluate_observation(await GitlabMergeObserver(remote.api).observe(remote.binding))
    assert result.state is (EligibilityState.WAITING if configured else EligibilityState.ELIGIBLE)
    if configured:
        assert result.reasons == (EligibilityReason.REQUIRED_CHECK_PENDING,)


@pytest.mark.parametrize(
    "setting,value", [("auto_devops_enabled", True), ("ci_config_path", "ci.yml@another/project"), ("ci_config_path", "https://example.test/ci.yml")]
)
async def test_native_or_external_ci_cannot_be_waived_by_empty_pipeline_list(remote, setting, value):
    remote.project.update(only_allow_merge_if_pipeline_succeeds=False)
    remote.project[setting] = value
    remote.pipelines.clear()
    remote.mr["head_pipeline"] = None
    result = evaluate_observation(await GitlabMergeObserver(remote.api).observe(remote.binding))
    assert result.state == EligibilityState.WAITING
    assert result.reasons == (EligibilityReason.REQUIRED_CHECK_PENDING,)


async def test_incomplete_project_ci_settings_cannot_claim_no_ci(remote):
    remote.project.update(only_allow_merge_if_pipeline_succeeds=False)
    del remote.project["auto_devops_enabled"]
    remote.pipelines.clear()
    remote.mr["head_pipeline"] = None
    with pytest.raises(EvidenceUnavailableError) as error:
        await GitlabMergeObserver(remote.api).observe(remote.binding)
    assert error.value.reason == EligibilityReason.CI_REQUIREMENTS_UNRESOLVED
