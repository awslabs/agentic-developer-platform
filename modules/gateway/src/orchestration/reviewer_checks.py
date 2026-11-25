"""Assigned-reviewer CI evidence and shared admission for native delivery."""

from __future__ import annotations

import copy
from dataclasses import asdict, replace
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.shared.database import get_session_factory

from .ci_failure_evidence import failure_details, redact_details
from .execution_policy import Action, CredentialScope, ResourceRef, authorize_action
from .merge_evidence import EligibilityReason, EvidenceUnavailableError, GitHubMergeObserver, evaluate_observation, evaluate_required_checks
from .merge_provider import MergeProvider
from .merge_review import load_merge_review
from .models import OrchestrationNode
from .pr_bindings import active_binding_for_node, binding_scope_matches
from .repository_connection import artifact_scope
from .review_cycle import CycleBlockedError
from .run_reports import RunReportError, authenticate_run_report
from .shared_cycle import validate_current_report_assignment
from .shared_policy import authorize_shared_action


class ReviewChecksRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    head_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    for_merge: bool = False


class ReviewMergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    head_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    base_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    method: str = Field(pattern=r"^(merge|squash)$")


async def observe_reviewer_checks(session, *, credential=None, head_sha, for_merge=False, provider=None, storage=None, protected=None):
    """Observe and authorize only; this public checks operation never merges."""
    return await _reviewer_operation(
        session, credential=credential, head_sha=head_sha, for_merge=for_merge, provider=provider, storage=storage, protected=protected
    )


async def _reviewer_operation(session, *, credential=None, head_sha, for_merge=False, provider=None, storage=None, protected=None, delivery=None):
    admission = {}

    async def assigned(*, check_review=True):
        if protected is None:
            row = await authenticate_run_report(session, credential, lock=False)
            execution, identity = await validate_current_report_assignment(session, row)
        else:
            row, execution, identity = await protected_assignment(session, *protected)
        if for_merge and execution.deadline_at and execution.deadline_at <= datetime.now(UTC):
            raise RunReportError("reviewer_deadline_exceeded", retryable=False)
        cycle = row.dispatch_metadata.get("review_cycle_input") or {}
        expected = row.dispatch_metadata.get("review_expect") or {}
        if (
            row.persona != "agent-codex-reviewer"
            or cycle.get("reviewer_owned_delivery") is not True
            or not expected
            or expected.get("author_run_id") == row.run_id
            or row.terminal_receipt
        ):
            raise RunReportError("review_checks_not_assigned", retryable=False)
        node = await session.get(OrchestrationNode, row.node_id, populate_existing=True)
        binding = await active_binding_for_node(session, org_id=row.org_id, node_id=row.node_id, attempt=row.attempt)
        if (
            binding is None
            or not binding_scope_matches(binding, node)
            or binding.repo != row.repo
            or binding.provider_repository_id != row.provider_repository_id
            or binding.installation_id != row.installation_id
            or artifact_scope(binding) != artifact_scope(row)
            or binding.pr_number != expected.get("pr_number")
            or binding.provider_pr_node_id != expected.get("provider_pr_node_id")
        ):
            raise RunReportError("review_checks_binding_changed", retryable=False)
        context = SimpleNamespace(execution=execution, identity=identity)
        if protected is None:
            await authorize_shared_action(
                session, context, node, binding, row.run_id, Action.MERGE if for_merge else Action.REVIEW, reserve=False, observation=True
            )
        else:
            from .review_cycle_dispatch import ReviewCycleServices

            authority = ReviewCycleServices(get_session_factory())
            if for_merge:
                from .dispatch import graph_address
                from .models import OrchestrationFlow
                from .runtime_policy import policy_github_permissions

                facts = await authority.authority_context(session, context, node, binding, row.run_id, Action.MERGE)
                # The reviewer already holds the repository-scoped repair token.
                # MERGE is checked independently against current policy; it does
                # not mint or delegate a broader worker capability.
                scope = (
                    CredentialScope.SCOPED
                    if (cycle.get("allow_story_repairs") is True and policy_github_permissions(facts[2].policy, Action.REPAIR))
                    else CredentialScope.UNSCOPABLE
                )
                flow = await session.get(OrchestrationFlow, node.flow_id)
                decision = authorize_action(
                    replace(facts[-1], credential_scope=scope),
                    Action.MERGE,
                    ResourceRef(repository_id=binding.repo, node_address=graph_address(node, flow_slug=flow.slug), org_id=node.org_id),
                    facts[2].plan_version,
                )
                if not decision.permitted:
                    raise CycleBlockedError(decision.reason.value)
            else:
                await authority.authorize(session, context, node, binding, row.run_id, Action.REVIEW)
        if for_merge and check_review:
            # Read-only authorization of an accepted review. The worker performs
            # the merge; this endpoint neither mutates GitHub nor schedules work.
            before_review = (row.run_id, binding.id, binding.revision, copy.deepcopy(row.dispatch_metadata))
            admission["review"] = await load_merge_review(
                session,
                context=SimpleNamespace(execution=execution, identity=identity),
                node=node,
                binding=binding,
                reviewer_run_id=row.run_id,
                raw_execution={"current_attempt": {"N": "1"}},
                head_sha=head_sha,
                storage=storage,
                release_before_io=True,
            )
            session.expunge_all()
            await session.rollback()
            row, binding = await assigned(check_review=False)
            if (row.run_id, binding.id, binding.revision, row.dispatch_metadata) != before_review:
                raise RunReportError("review_checks_unavailable", retryable=True)
        admission["execution"], admission["identity"] = execution, identity
        return row, binding

    row, binding = await assigned()
    assignment = (row.run_id, binding.id, binding.revision, copy.deepcopy(row.dispatch_metadata))
    session.expunge_all()
    await session.rollback()
    provider = provider or MergeProvider()
    gitlab = artifact_scope(binding)[0] == "gitlab"
    if delivery is not None:
        if not for_merge or not gitlab or binding.head_sha != head_sha:
            raise RunReportError("review_merge_not_assigned")
        # A lost response must reconcile the retained pre-merge evidence, never
        # replace it with a new (already merged) CI observation.
        delivered = await provider.read(binding)
        if delivered.merged:
            from .reviewer_ci_receipt import accepted

            current, current_binding = await assigned()
            if (current.run_id, current_binding.id, current_binding.revision, current.dispatch_metadata) != assignment:
                raise RunReportError("review_checks_unavailable", retryable=True)
            context = SimpleNamespace(execution=admission["execution"], identity=admission["identity"])
            receipt = await accepted(
                session, context=context, binding=current_binding, run_id=current.run_id, review=admission["review"], state=delivered
            )
            if delivered.head_sha != head_sha or not delivered.merge_sha or receipt is None or receipt.get("base_sha") != delivery.base_sha:
                raise RunReportError("review_merge_unverifiable")
            return {"contract_version": 1, "head_sha": head_sha, "merged": True, "merge_sha": delivered.merge_sha}
    if not gitlab:
        actions_available = True
        try:
            token = await provider.token(binding, evidence=True, actions=True)
        except httpx.HTTPStatusError as error:
            if error.response.status_code not in {403, 422} or "permission" not in error.response.text.lower():
                raise
            token = await provider.token(binding, evidence=True)
            actions_available = False
    async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
        if gitlab:
            from .gitlab_merge import observe_gitlab

            observation, _ = await observe_gitlab(binding, client=client)
        else:
            observer = GitHubMergeObserver(client, token, lambda: datetime.now(UTC))
            observation = await observer.observe(binding)
        if observation.head_sha != head_sha:
            raise RunReportError("review_checks_head_changed", retryable=False)
        reasons, checks = evaluate_required_checks(observation)
        # Bounded provider output supplies concrete failure context to the same
        # repair thread. The model does not receive the observation credential.
        failures = []
        for check in checks:
            if check.state in {"success", "skipped", "neutral", "pending"}:
                continue
            item = asdict(check)
            if check.source == "check_run" and len(failures) < 4:
                raw = await observer.get(f"/repos/{binding.repo}/check-runs/{check.provider_id}", kind="failed_check")
                if raw.get("head_sha") != head_sha or raw.get("id") != check.provider_id:
                    raise RunReportError("review_checks_head_changed", retryable=False)
                if (
                    raw.get("name") != check.name
                    or (raw.get("app") or {}).get("id") != check.app_id
                    or (raw.get("check_suite") or {}).get("id") != check.check_suite_id
                ):
                    raise RunReportError("review_checks_identity_changed", retryable=False)
                output = raw.get("output") or {}
                detail = "\n".join(str(output.get(key) or "") for key in ("title", "summary", "text")).strip()
                if detail:
                    item["details"] = redact_details(detail, token=token)
                else:
                    item.update(await failure_details(observer, binding.repo, raw, head_sha, actions_available=actions_available))
            failures.append(item)
        session.expire_all()
        current, current_binding = await assigned()
        if (current.run_id, current_binding.id, current_binding.revision, current.dispatch_metadata) != assignment:
            # Both reads authenticated the current assignment, but this provider
            # observation straddled a revision. Refuse it and use the existing
            # bounded, model-free checks retry. The next request must authenticate
            # and authorize again; revoked ownership still fails in assigned().
            raise RunReportError("review_checks_unavailable", retryable=True)
    state = "failed" if EligibilityReason.REQUIRED_CHECK_FAILED in reasons else "pending" if reasons else "passed"
    result = {
        "contract_version": 1,
        "run_id": row.run_id,
        "attempt": row.attempt,
        "head_sha": observation.head_sha,
        "base_sha": observation.base_sha,
        "open": observation.open,
        "merged": observation.merged,
        "base_repair_required": observation.mergeable is False
        or observation.mergeable_state == "dirty"
        or (observation.requirements.strict_checks and observation.mergeable_state == "behind"),
        "state": state,
        "reasons": [r.value for r in reasons],
        "checks": [asdict(check) for check in checks][:100],
        "failures": failures[:4],
    }
    if for_merge:
        if gitlab and observation.merged:
            # A concurrent request may have delivered this head. Preserve the
            # pre-merge receipt so the next request can reconcile that delivery.
            raise RunReportError("review_merge_requirements_changed", retryable=True)
        eligibility = evaluate_observation(observation)
        methods = observation.requirements.allowed_merge_methods
        result.update(
            merge_state=eligibility.state.value,
            merge_reasons=[reason.value for reason in eligibility.reasons],
            merge_method="queue"
            if observation.requirements.queue_required
            else next((m for m in ("squash", "merge", "rebase") if m in methods), None),
            pr_node_id=observation.pr_node_id,
        )
        from .reviewer_ci_receipt import record

        result["ci_receipt"] = await record(
            session,
            execution=admission["execution"],
            identity=admission["identity"],
            binding=current_binding,
            run_id=current.run_id,
            review=admission["review"],
            observation=observation,
            eligibility=eligibility,
            checks=checks,
        )
    if delivery is not None:
        from .reviewer_merge import deliver_gitlab_review

        if result["base_sha"] != delivery.base_sha:
            raise RunReportError("review_merge_requirements_changed", retryable=True)

        async def reauthorize():
            # All assignment, accepted review, claim, policy and native CI checks
            # run again immediately before the protected provider mutation.
            fresh = await observe_reviewer_checks(
                session, credential=credential, head_sha=head_sha, for_merge=True, provider=provider, storage=storage, protected=protected
            )
            await session.commit()
            return fresh

        await session.commit()  # Durable CI evidence must precede the merge.
        return await deliver_gitlab_review(binding, result, method=delivery.method, provider=provider, reauthorize=reauthorize)
    return result


async def review_checks(body: ReviewChecksRequest, request: Request):
    try:
        async with get_session_factory()() as session:
            result = await observe_reviewer_checks(
                session, credential=request.headers.get("X-Adp-Report-Credential", ""), head_sha=body.head_sha, for_merge=body.for_merge
            )
            await session.commit()
            return result
    except RunReportError as error:
        raise HTTPException(503 if error.retryable else 409, error.code) from None
    except CycleBlockedError as error:
        raise HTTPException(409, error.reason) from None
    except EvidenceUnavailableError as error:
        if error.reason is EligibilityReason.CI_REQUIREMENTS_UNRESOLVED:
            raise HTTPException(409, error.reason.value) from None
        raise HTTPException(503, "review_checks_unavailable") from None
    except httpx.HTTPError:
        raise HTTPException(503, "review_checks_unavailable") from None


async def protected_assignment(session, request, runtime):
    """Use the existing workload-bound credential and committed dispatcher receipt."""
    from starlette.concurrency import run_in_threadpool

    from src.agentauth.run_services import live_context

    from .execution_state import OutcomeKind
    from .execution_store import load_execution
    from .handoff import identity_for_attempt
    from .review_assignment import review_assignment

    _, _, record, _ = await live_context(request, runtime)
    raw = await run_in_threadpool(runtime.store._read, f"TENANT#{record.tenant_id}", f"EXEC#{record.invocation_id}")
    node_id = (raw or {}).get("orchestration_node_id", {}).get("S")
    attempt = int((raw or {}).get("orchestration_node_attempt", {}).get("N", "0"))
    if not node_id or attempt < 1:
        raise RunReportError("review_checks_not_assigned")
    identity = await identity_for_attempt(session, org_id=record.tenant_id, node_id=node_id, attempt=attempt)
    loaded = await load_execution(session, identity=identity) if identity else None
    metadata = await review_assignment(session, org_id=record.tenant_id, node_id=node_id, run_id=record.invocation_id)
    if loaded is None or loaded.kind is not OutcomeKind.APPLIED or not metadata:
        raise RunReportError("execution_assignment_unverifiable")
    source = metadata["source_ref"]
    row = SimpleNamespace(
        run_id=record.invocation_id,
        org_id=record.tenant_id,
        node_id=node_id,
        attempt=attempt,
        persona=metadata["persona"],
        repo=source["repo"],
        installation_id=None if source.get("provider") == "gitlab" else int(source["installation_id"]),
        provider=source.get("provider", "github"),
        provider_instance=source.get("instance", "https://github.com"),
        provider_repository_id=source["provider_repository_id"],
        terminal_receipt=None,
        dispatch_metadata=metadata,
    )
    return row, loaded.record, identity


async def protected_review_checks(body, request, runtime):
    try:
        async with get_session_factory()() as session:
            result = await observe_reviewer_checks(session, head_sha=body.head_sha, for_merge=body.for_merge, protected=(request, runtime))
            await session.commit()
            return result
    except RunReportError as error:
        raise HTTPException(503 if error.retryable else 409, error.code) from None
    except CycleBlockedError as error:
        raise HTTPException(409, error.reason) from None
    except EvidenceUnavailableError as error:
        if error.reason is EligibilityReason.CI_REQUIREMENTS_UNRESOLVED:
            raise HTTPException(409, error.reason.value) from None
        raise HTTPException(503, "review_checks_unavailable") from None
    except httpx.HTTPError:
        raise HTTPException(503, "review_checks_unavailable") from None
