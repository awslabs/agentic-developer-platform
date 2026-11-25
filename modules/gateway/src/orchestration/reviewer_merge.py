"""Authenticated reviewer delivery through the existing native owner boundary."""

import httpx
from fastapi import HTTPException, Request

from src.agentauth.github_provider import ProviderUnavailableError
from src.shared.database import get_session_factory

from .merge_evidence import EvidenceUnavailableError
from .review_cycle import CycleBlockedError
from .reviewer_checks import ReviewMergeRequest, _reviewer_operation
from .run_reports import RunReportError


def require_eligible(observation, expected, method):
    if (
        any(observation.get(key) != expected.get(key) for key in ("run_id", "attempt", "head_sha", "base_sha", "pr_node_id"))
        or observation.get("state") != "passed"
        or observation.get("merge_state") != "eligible"
        or observation.get("merge_method") != method
        or observation.get("base_repair_required")
        or not observation.get("open")
        or observation.get("merged")
    ):
        raise RunReportError("review_merge_requirements_changed", retryable=True)


async def deliver_gitlab_review(binding, observation, *, method, provider, reauthorize):
    require_eligible(observation, observation, method)
    state = await provider.read(binding)
    if state.head_sha != observation["head_sha"] or state.base_sha != observation["base_sha"] or not state.open or state.merged:
        raise RunReportError("review_merge_requirements_changed", retryable=True)

    async def authorize():
        require_eligible(await reauthorize(), observation, method)

    # perform_gitlab keeps the owner's temporary credential in the control plane
    # and reauthorizes current Product/native membership before this callback.
    from .gitlab_merge import perform_gitlab

    await perform_gitlab(binding, state, method=method, reauthorize=authorize, client=provider.client)
    after = await provider.read(binding)
    if not after.merged or after.head_sha != observation["head_sha"] or not after.merge_sha:
        raise RunReportError("review_merge_unverifiable", retryable=True)
    return {"contract_version": 1, "head_sha": after.head_sha, "merged": True, "merge_sha": after.merge_sha}


async def handle_review_merge(body, request, *, runtime=None):
    try:
        async with get_session_factory()() as session:
            result = await _reviewer_operation(
                session,
                credential=request.headers.get("X-Adp-Report-Credential", "") if runtime is None else None,
                head_sha=body.head_sha,
                for_merge=True,
                protected=(request, runtime) if runtime is not None else None,
                delivery=body,
            )
            await session.commit()
            return result
    except RunReportError as error:
        raise HTTPException(503 if error.retryable else 409, error.code) from None
    except CycleBlockedError as error:
        raise HTTPException(409, error.reason) from None
    except (EvidenceUnavailableError, ProviderUnavailableError, httpx.HTTPError):
        raise HTTPException(503, "review_merge_unavailable") from None


async def review_merge(body: ReviewMergeRequest, request: Request):
    return await handle_review_merge(body, request)
