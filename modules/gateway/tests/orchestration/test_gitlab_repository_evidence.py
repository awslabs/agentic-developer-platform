"""Native CI evidence remains bound to the accepted GitLab merge and head."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from src.orchestration.gitlab_repository_evidence import GitlabRepositoryEvidence
from src.orchestration.repository_evaluation_contract import PullReceipt, RepositoryEvaluationSpecification
from src.orchestration.review_cycle import CycleBlockedError
from tests.orchestration.test_gitlab_merge import HEAD, INSTANCE, MERGE, REPO, remote  # noqa: F401


def specification():
    return RepositoryEvaluationSpecification.model_validate(
        {
            "evidence_schema": "repository-evaluation/v1",
            "runner": {
                "adapter": "engine-repository-evidence-v1",
                "repository": REPO,
                "repository_id": 27,
                "harness_sha256": "a" * 64,
                "repository_connection": {"provider": "gitlab", "instance": INSTANCE, "project_id": 27},
            },
            "predecessors": [{"address": "flow/epic/wave/story", "required_checks": [{"provider": "gitlab", "name": "test"}]}],
        }
    )


@pytest.mark.parametrize(
    "fault", [None, "old-head", "wrong-mr", "closed", "failed", "manual", "retry", "wrong-instance", "missing-review", "duplicate-job"]
)
async def test_only_current_merged_reviewed_head_with_successful_jobs_can_pass(remote, fault):  # noqa: F811
    remote.mr.update(state="merged", merge_commit_sha=MERGE, merged_at="2026-01-01T00:00:00Z")
    source = {
        "provider": "gitlab",
        "provider_instance": INSTANCE,
        "pr_number": 9,
        "provider_pr_node_id": "345",
        "head_sha": HEAD,
        "merge_sha": MERGE,
        "binding_id": "binding-a",
        "merge_operation_key": "merge-a",
        "review_ref": "protected:review-a",
        "required_checks": [{"provider": "gitlab", "name": "test"}],
    }
    if fault == "old-head":
        remote.mr["head_pipeline"]["sha"] = "b" * 40
    elif fault == "wrong-mr":
        source["provider_pr_node_id"] = "999"
    elif fault == "closed":
        remote.mr["state"] = "closed"
    elif fault in {"failed", "manual"}:
        remote.jobs[0].update(status=fault, allow_failure=True)
    elif fault == "retry":
        original = remote.api.jobs
        reads = 0

        async def jobs(pipeline):
            nonlocal reads
            reads += 1
            observed = await original(pipeline)
            if reads > 1:
                observed[0]["id"] += 1
            return observed

        remote.api.jobs = jobs
    elif fault == "wrong-instance":
        source["provider_instance"] = "https://other.example.test"
    elif fault == "missing-review":
        source.pop("review_ref")
    elif fault == "duplicate-job":
        remote.jobs.append({**deepcopy(remote.jobs[0]), "id": 235})
    provider = GitlabRepositoryEvidence()
    if fault:
        with pytest.raises(CycleBlockedError):
            await provider.observe(remote.binding, specification(), [source])
    else:
        result = await provider.observe(remote.binding, specification(), [source])
        assert result["mandatory_passed"] is True
        receipt = PullReceipt.model_validate(result["pull_requests"][0])
        assert receipt.provider == "gitlab" and receipt.provider_instance == INSTANCE
        assert receipt.review_acceptance == "engine"
        assert receipt.checks[0].pipeline_id == 123 and receipt.checks[0].job_id == 234
    assert all(request.method == "GET" for request in remote.requests)


def test_github_checks_cannot_be_used_for_a_gitlab_repository():
    spec = specification().model_dump()
    spec["predecessors"][0]["required_checks"] = [{"name": "test", "app_id": 1}]
    with pytest.raises(ValidationError, match="selected repository provider"):
        RepositoryEvaluationSpecification.model_validate(spec)


def test_gitlab_project_connection_must_match_the_runner():
    spec = specification().model_dump()
    spec["runner"]["repository_connection"]["project_id"] = 28
    with pytest.raises(ValidationError, match="identity disagrees"):
        RepositoryEvaluationSpecification.model_validate(spec)
