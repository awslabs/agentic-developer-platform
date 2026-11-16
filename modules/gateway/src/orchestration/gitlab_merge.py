"""GitLab merge requirements and current-head pipeline evidence.

GitLab's detailed merge status is its effective approval/discussion/rule result.
Unknown or incomplete statuses remain blocked. The engine independently requires
an authenticated review artifact; a GitLab note is never treated as an approval.
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import quote

from .gitlab_provider import GitlabFlowClient
from .merge_evidence import (
    CheckEvidence,
    CheckRequirement,
    EligibilityReason,
    EvidenceUnavailableError,
    PullRequestObservation,
    RepositoryRequirements,
    SourceEvidence,
    _boolean,
    _integer,
    _object,
    _sha,
    _text,
    evaluate_required_checks,
)
from .pr_bindings import MergeEvidence
from .review_cycle import CycleBlockedError

_PENDING = {"created", "waiting_for_resource", "preparing", "pending", "running", "manual", "scheduled"}


def ci_state(status, *, optional=False, skipped=False):
    if status == "success" or (optional and status in {"failed", "canceled", "manual", "skipped"}) or (skipped and status == "skipped"):
        return "success"
    if status in _PENDING:
        return "pending"
    if status in {"failed", "canceled", "skipped"}:
        return "failure"
    raise EvidenceUnavailableError(EligibilityReason.INCOMPLETE_OBSERVATION)


class GitlabMergeObserver:
    def __init__(self, provider, clock=lambda: datetime.now(UTC)):
        self.provider, self.clock = provider, clock
        self.last_mr = None

    async def observe(self, binding):
        try:
            return await self._observe(binding)
        except CycleBlockedError as exc:
            raise EvidenceUnavailableError(EligibilityReason.PROVIDER_UNAVAILABLE) from exc

    async def _observe(self, binding):
        api = self.provider
        mr = await api.merge_request(binding.pr_number)
        if str(mr["id"]) != binding.provider_pr_node_id:
            raise EvidenceUnavailableError(EligibilityReason.SCOPE_CHANGED)
        head = mr["sha"]
        project = _object(await api.get("/"))
        if project.get("id") != binding.provider_repository_id or project.get("path_with_namespace") != binding.repo:
            raise EvidenceUnavailableError(EligibilityReason.SCOPE_CHANGED)
        require_ci = _boolean(project.get("only_allow_merge_if_pipeline_succeeds"))
        require_discussions = _boolean(project.get("only_allow_merge_if_all_discussions_are_resolved"))
        merge_method = project.get("merge_method")
        if merge_method not in {"merge", "rebase_merge", "ff"}:
            raise EvidenceUnavailableError(EligibilityReason.UNSUPPORTED_RULE)
        squash = project.get("squash_option")
        if squash not in {"never", "always", "default_on", "default_off"}:
            raise EvidenceUnavailableError(EligibilityReason.INCOMPLETE_OBSERVATION)
        methods = ("squash",) if squash == "always" else ("merge",) if squash == "never" else ("merge", "squash")
        branch = _object(await api.get(f"/repository/branches/{quote(mr['target_branch'], safe='')}"))
        if branch.get("name") != mr["target_branch"]:
            raise EvidenceUnavailableError(EligibilityReason.SCOPE_CHANGED)
        _boolean(branch.get("protected"))
        base = _sha(_object(branch.get("commit")).get("id"))
        pipelines = await api.pages(f"/merge_requests/{binding.pr_number}/pipelines")
        if any(not isinstance(p, dict) or type(p.get("id")) is not int or p["id"] < 1 for p in pipelines):
            raise EvidenceUnavailableError(EligibilityReason.INCOMPLETE_OBSERVATION)
        matching = [p for p in pipelines if p.get("sha") == head]
        advertised = mr.get("head_pipeline")
        if advertised is not None:
            advertised = _object(advertised)
            if advertised.get("sha") != head:
                # Merged-results pipelines require an explicit diff-head attestation.
                # Do not reuse a branch pipeline to cover a different merge result.
                matching = []
            elif not any(p["id"] == advertised.get("id") for p in matching):
                raise EvidenceUnavailableError(EligibilityReason.INCOMPLETE_OBSERVATION)
            else:
                matching = [p for p in matching if p["id"] == advertised["id"]]
        checks = []
        requirements = []
        if matching:
            pipeline = await api.pipeline(max(matching, key=lambda p: p["id"])["id"], head)
            jobs = await api.jobs(pipeline)
            pipeline_status = ci_state(pipeline.get("status"), skipped=project.get("allow_merge_on_skipped_pipeline") is True)
            checks.append(CheckEvidence("GitLab pipeline", None, pipeline_status, pipeline["id"], "gitlab_pipeline"))
            requirements.append(CheckRequirement("GitLab pipeline"))
            for job in jobs:
                # A successful GitLab pipeline may contain conditionally skipped jobs.
                # Blocking manual jobs remain pending; allowed failures are optional.
                name = _text(job.get("name"))
                state = ci_state(job.get("status"), optional=job["allow_failure"], skipped=pipeline_status == "success")
                checks.append(CheckEvidence(name, None, state, job["id"], "gitlab_job", pipeline["id"]))
                requirements.append(CheckRequirement(name))
        elif require_ci or pipelines or advertised or await self.configured_ci(project, head, base):
            checks.append(CheckEvidence("GitLab pipeline", None, "pending", 0, "gitlab_pipeline"))
            requirements.append(CheckRequirement("GitLab pipeline"))
        status = _text(mr.get("detailed_merge_status"))
        state, mergeable = "blocked", True
        if status == "mergeable":
            state, mergeable = "clean", True
        elif status in {"checking", "unchecked", "preparing", "approvals_syncing"}:
            state, mergeable = "unknown", None
        elif status in {"conflict", "need_rebase"}:
            state, mergeable = "dirty", False
        if require_discussions and not _boolean(mr.get("blocking_discussions_resolved")):
            state, mergeable = "blocked", True
        review_decision = "REVIEW_REQUIRED" if status in {"not_approved", "requested_changes"} else None
        if status == "requested_changes":
            review_decision = "CHANGES_REQUESTED"
        # Retain a bounded audit digest for every API read, and recheck the MR
        # after the CI/rules reads so head or requirement changes cannot pass.
        again = await api.merge_request(binding.pr_number)
        stable = (
            "id",
            "iid",
            "sha",
            "source_branch",
            "target_branch",
            "state",
            "draft",
            "detailed_merge_status",
            "blocking_discussions_resolved",
            "head_pipeline",
            "merge_commit_sha",
            "squash_commit_sha",
        )
        if any(mr.get(key) != again.get(key) for key in stable):
            raise EvidenceUnavailableError(EligibilityReason.HEAD_CHANGED)
        self.last_mr = again
        merged = mr["state"] == "merged"
        commit = (mr.get("merge_commit_sha") or mr.get("squash_commit_sha")) if merged else None
        return PullRequestObservation(
            repository_id=binding.provider_repository_id,
            repo=binding.repo,
            pr_number=binding.pr_number,
            pr_node_id=str(mr["id"]),
            head_sha=head,
            base_sha=base,
            base_ref=mr["target_branch"],
            author_id=_integer(_object(mr.get("author")).get("id"), minimum=1),
            open=mr["state"] == "opened",
            merged=merged,
            merge_commit_sha=_sha(commit) if merged else None,
            draft=_boolean(mr.get("draft")),
            mergeable=mergeable,
            mergeable_state=state,
            review_decision=review_decision,
            # Native requirements are evaluated by GitLab. The engine review is
            # checked separately; no fabricated per-user/head approval is needed.
            requirements=RepositoryRequirements(
                tuple(dict.fromkeys(requirements)),
                0,
                False,
                False,
                merge_method != "merge",
                False,
                checks_declared=True,
                allowed_merge_methods=methods,
            ),
            checks=tuple(checks),
            reviews=(),
            observed_at=self.clock(),
            sources=tuple(SourceEvidence("gitlab_observation", **source) for source in api.observations),
        )

    async def configured_ci(self, project, head, base):
        """A missing pipeline is not proof that GitLab rules selected no jobs.

        GitLab evaluates includes, workflow/rules, changes, manual jobs and child
        pipelines. Wait for that native result; never emulate its expression
        language or infer success from an empty pipelines response.
        """
        if type(project.get("auto_devops_enabled")) is not bool or "ci_config_path" not in project:
            raise EvidenceUnavailableError(EligibilityReason.CI_REQUIREMENTS_UNRESOLVED)
        if project["auto_devops_enabled"]:
            return True
        path = project.get("ci_config_path") or ".gitlab-ci.yml"
        if not isinstance(path, str) or "://" in path or "@" in path:
            # External configuration cannot establish a no-CI exemption locally.
            return True
        for revision in dict.fromkeys((base, head)):
            config = await self.provider.get(f"/repository/files/{quote(path, safe='')}", params={"ref": revision}, absent=True)
            if config is not None:
                if not isinstance(config, dict) or config.get("file_path") != path or config.get("ref") != revision:
                    raise EvidenceUnavailableError(EligibilityReason.CI_REQUIREMENTS_UNRESOLVED)
                return True
        return False

    def evidence(self, observation):
        reasons, _ = evaluate_required_checks(observation)
        mr = self.last_mr
        return MergeEvidence(
            provider="gitlab",
            provider_instance=self.provider.binding.provider_instance,
            merged=observation.merged,
            head_sha=observation.head_sha,
            checks_successful=not reasons,
            review_approved=False,  # Only the authenticated engine review can establish this.
            merge_commit_sha=observation.merge_commit_sha,
            merged_at=mr.get("merged_at"),
            url=mr["web_url"],
            provider_repository_id=observation.repository_id,
            provider_pr_node_id=observation.pr_node_id,
            checks_state="SUCCESS"
            if not reasons
            else "PENDING"
            if all(r == EligibilityReason.REQUIRED_CHECK_PENDING for r in reasons)
            else "FAILURE",
            review_state=observation.review_decision,
            draft=observation.draft,
            mergeable=str(observation.mergeable),
            merge_state=mr["detailed_merge_status"],
        )


async def observe_gitlab(binding, *, client=None, clock=lambda: datetime.now(UTC)):
    api = await GitlabFlowClient.for_binding(binding, client=client)
    observer = GitlabMergeObserver(api, clock)
    observation = await observer.observe(binding)
    return observation, observer.evidence(observation)


async def read_gitlab(binding, *, client=None, clock=lambda: datetime.now(UTC)):
    from .merge_provider import MergeState

    api = await GitlabFlowClient.for_binding(binding, client=client)
    mr = await api.merge_request(binding.pr_number)
    if str(mr["id"]) != binding.provider_pr_node_id:
        raise CycleBlockedError("merge_provider_identity_changed")
    branch = _object(await api.get(f"/repository/branches/{quote(mr['target_branch'], safe='')}"))
    if branch.get("name") != mr["target_branch"]:
        raise CycleBlockedError("merge_provider_identity_changed")
    merged = mr["state"] == "merged"
    when = mr.get("merged_at") if merged else None
    if merged:
        timestamp = datetime.fromisoformat(when.replace("Z", "+00:00"))
        if timestamp.tzinfo is None or timestamp > clock():
            raise CycleBlockedError("merge_timestamp_unverifiable")
    return MergeState(
        mr["sha"],
        _sha(_object(branch.get("commit")).get("id")),
        mr["source_branch"],
        mr["target_branch"],
        merged,
        mr["state"] == "opened",
        _sha(mr.get("merge_commit_sha") or mr.get("squash_commit_sha")) if merged else None,
        when,
        None,
        clock().isoformat(),
    )


async def perform_gitlab(binding, state, *, method, reauthorize, client=None, clock=lambda: datetime.now(UTC)):
    if method not in {"merge", "squash"}:
        raise CycleBlockedError("gitlab_merge_method_unsupported")
    current = await read_gitlab(binding, client=client, clock=clock)
    if current.merged and current.head_sha == state.head_sha:
        return {"merged": True, "sha": current.merge_sha}
    if (current.head_sha, current.base_sha, current.head_ref, current.base_ref, current.open) != (
        state.head_sha,
        state.base_sha,
        state.head_ref,
        state.base_ref,
        True,
    ):
        raise CycleBlockedError("gitlab_merge_assignment_changed")
    api = await GitlabFlowClient.for_binding(binding, client=client)
    # The existing controller verifies engine review and full repository evidence
    # in this callback immediately before the native, expected-head merge.
    await reauthorize()
    result, _ = await api.request(
        "PUT", f"/merge_requests/{binding.pr_number}/merge", body={"sha": state.head_sha, "squash": method == "squash", "auto_merge": False}
    )
    if (
        not isinstance(result, dict)
        or str(result.get("id")) != binding.provider_pr_node_id
        or result.get("iid") != binding.pr_number
        or result.get("project_id") != binding.provider_repository_id
        or result.get("sha") != state.head_sha
        or result.get("state") != "merged"
    ):
        from src.agentauth.github_provider import ProviderUnavailableError

        raise ProviderUnavailableError("GitLab merge outcome requires reconciliation")
    return {"merged": True, "sha": _sha(result.get("merge_commit_sha") or result.get("squash_commit_sha"))}
