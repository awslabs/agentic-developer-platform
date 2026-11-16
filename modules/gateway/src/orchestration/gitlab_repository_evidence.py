"""Read GitLab CI for merged, independently reviewed flow predecessors.

The shared repository evaluator supplies protected merge receipts and rechecks
their accepted graph, claim and review identities at settlement. This adapter
only observes their exact MR heads and current pipeline jobs; it dispatches no
pipeline and never treats an issue closure as delivery evidence.
"""

from datetime import UTC, datetime

from .gitlab_provider import GitlabFlowClient
from .repository_evaluation_provider import require, timestamp


class GitlabRepositoryEvidence:
    def __init__(self, *, client=None, clock=lambda: datetime.now(UTC)):
        self.client, self.clock = client, clock

    async def token(self, binding, *, write=False):
        require(not write, "read_only")
        api = await GitlabFlowClient.for_binding(binding, client=self.client)
        return api.credential["token"]

    async def observe(self, binding, spec, sources):
        connection = spec.runner.repository_connection
        require(
            connection is not None
            and connection.provider == "gitlab"
            and binding.provider == "gitlab"
            and binding.provider_instance == connection.instance
            and binding.provider_repository_id == connection.project_id == spec.runner.repository_id
            and binding.repo == spec.runner.repository,
            "repository_changed",
        )
        require(not spec.producer and not spec.workflows and not spec.external_pull_requests and sources, "gitlab_evaluation_scope_invalid")
        api = await GitlabFlowClient.for_binding(binding, client=self.client)
        pulls = []
        for source in sources:
            require(
                source.get("provider") == "gitlab"
                and source.get("provider_instance") == binding.provider_instance
                and source.get("binding_id")
                and source.get("merge_operation_key")
                and source.get("review_ref")
                and source.get("required_checks")
                and not source.get("accepted_merge_decision_id"),
                "gitlab_merge_receipt_required",
            )
            mr = await api.merge_request(source["pr_number"])
            require(
                str(mr["id"]) == source["provider_pr_node_id"]
                and mr["sha"] == source["head_sha"]
                and mr["state"] == "merged"
                and (mr.get("merge_commit_sha") or mr.get("squash_commit_sha")) == source["merge_sha"]
                and timestamp(mr.get("merged_at")) <= self.clock(),
                "merge_request_identity_or_merge_changed",
            )
            advertised = mr.get("head_pipeline")
            require(isinstance(advertised, dict) and advertised.get("sha") == source["head_sha"], "gitlab_pipeline_head_changed")
            pipeline = await api.pipeline(advertised.get("id"), source["head_sha"])
            require(pipeline.get("status") == "success", "gitlab_pipeline_not_successful")
            jobs = await api.jobs(pipeline)
            checks = []
            for expected in source["required_checks"]:
                require(expected.get("provider") == "gitlab", "required_check_provider_changed")
                matches = [job for job in jobs if job.get("name") == expected["name"]]
                require(len(matches) == 1, "required_check_missing_or_ambiguous")
                job = matches[0]
                require(job.get("status") == "success", "required_check_not_successful")
                checks.append(
                    dict(provider="gitlab", name=expected["name"], pipeline_id=pipeline["id"], job_id=job["id"], head_sha=source["head_sha"])
                )
            # A retry can replace a job without changing pipeline ID. Fence both
            # its job set and MR association after collecting all required jobs.
            fresh_pipeline = await api.pipeline(pipeline["id"], source["head_sha"])
            fresh_jobs = await api.jobs(fresh_pipeline)
            fresh_mr = await api.merge_request(source["pr_number"])
            require(
                fresh_pipeline.get("status") == "success"
                and self.job_identity(fresh_jobs) == self.job_identity(jobs)
                and all(
                    fresh_mr.get(key) == mr.get(key)
                    for key in (
                        "id",
                        "iid",
                        "sha",
                        "state",
                        "merge_commit_sha",
                        "squash_commit_sha",
                        "merged_at",
                        "head_pipeline",
                    )
                ),
                "gitlab_pipeline_changed",
            )
            pulls.append(
                {
                    **{key: value for key, value in source.items() if key != "required_checks"},
                    "merged_at": mr["merged_at"],
                    "checks": checks,
                    "review_acceptance": "engine",
                }
            )
        return dict(pull_requests=pulls, workflows=[], mandatory_passed=True)

    @staticmethod
    def job_identity(jobs):
        return sorted((job["id"], job.get("name"), job.get("status"), job.get("allow_failure")) for job in jobs)
