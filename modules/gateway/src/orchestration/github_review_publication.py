"""Independently verify shared-App engine publication, never a formal approval."""

from __future__ import annotations

import hashlib
import re
from contextlib import AsyncExitStack

import httpx

from .review_evidence import ReviewEvidenceError, ReviewEvidenceRefusal, _contract_models


class ReviewPublicationUnavailable(httpx.RequestError):
    """Transient native read failure; existing retained-review retries own recovery."""


async def verify_review_publication(binding, result, *, client=None, token=None, app_id=None):
    """Read the protected binding's App, exact PR, and latest native review comment.

    Callers first validate the artifact against authenticated run/claim/attempt
    state. A body marker is only a binding: provider App attribution and the
    server-resolved installation authenticate its publisher independently.
    """
    if result.publication.outcome.value != "engine-recorded" or result.repository.provider != "github":
        return
    try:
        from src.knowledge.github_app_service import mint_installation_token_with_expiry, resolve_tenant_app_credentials

        from .merge_evidence import latest_app_review_comment

        reference = re.fullmatch(r"github-comment:([1-9][0-9]*):([1-9][0-9]*)", result.publication.reference or "")
        if (
            not reference
            or int(reference[1]) != binding.pr_number
            or result.repository.repo != binding.repo
            or result.repository.provider_repository_id != binding.provider_repository_id
            or result.subject.provider_pr_node_id != binding.provider_pr_node_id
            or result.lineage.author_run_id == result.lineage.reviewer_run_id
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", binding.repo)
            or any(part in {".", ".."} for part in binding.repo.split("/"))
            or type(binding.installation_id) is not int
            or binding.installation_id < 1
        ):
            raise ValueError()
        if token is None or app_id is None:
            app_id, key = await resolve_tenant_app_credentials(binding.org_id)
            token, _ = await mint_installation_token_with_expiry(
                app_id,
                key,
                binding.installation_id,
                repositories=[binding.repo.split("/", 1)[1]],
                permissions={"metadata": "read", "pull_requests": "read"},
            )
        async with AsyncExitStack() as stack:
            client = client or await stack.enter_async_context(httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False))

            async def read_pr():
                response = await client.get(
                    f"https://api.github.com/repos/{binding.repo}/pulls/{binding.pr_number}",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                    follow_redirects=False,
                )
                response.raise_for_status()
                if len(response.content) > 4 * 1024 * 1024:
                    raise ValueError()
                pr = response.json()
                repository = pr["base"]["repo"]
                if (
                    type(pr["number"]) is not int
                    or pr["number"] != binding.pr_number
                    or pr["node_id"] != binding.provider_pr_node_id
                    or type(repository["id"]) is not int
                    or repository["id"] != binding.provider_repository_id
                    or repository["full_name"].casefold() != binding.repo.casefold()
                    or pr["head"]["sha"] != result.subject.reviewed_head_sha
                    or pr["user"]["type"] != "Bot"
                    or type(pr["user"]["id"]) is not int
                ):
                    raise ValueError()
                return pr["user"]["id"]

            author = await read_pr()
            comment = await latest_app_review_comment(
                client,
                token=token,
                repo=binding.repo,
                pr_number=binding.pr_number,
                app_id=app_id,
            )
            if (
                comment is None
                or type(comment["id"]) is not int
                or comment["id"] != int(reference[2])
                or (comment.get("user") or {}).get("id") != author
                or not isinstance(comment.get("body"), str)
                or hashlib.sha256(comment["body"].encode()).hexdigest() != result.publication.content_sha256
                or not _contract_models().github_engine_review_matches(
                    comment.get("body"),
                    repository_id=binding.provider_repository_id,
                    pr_node_id=binding.provider_pr_node_id,
                    pr_number=binding.pr_number,
                    reviewer_run_id=result.lineage.reviewer_run_id,
                    head_sha=result.subject.reviewed_head_sha,
                    verdict=result.verdict.value,
                )
                or await read_pr() != author
            ):
                raise ValueError()
    except (httpx.TransportError, TimeoutError):
        raise ReviewPublicationUnavailable("GitHub engine review publication temporarily unavailable") from None
    except httpx.HTTPStatusError as error:
        if (
            error.response.status_code in {408, 429}
            or error.response.status_code >= 500
            or (error.response.status_code == 403 and error.response.headers.get("x-ratelimit-remaining") == "0")
        ):
            raise ReviewPublicationUnavailable("GitHub engine review publication temporarily unavailable") from None
        raise ReviewEvidenceError(ReviewEvidenceRefusal.ARTIFACTS_UNVERIFIED, "GitHub engine review publication could not be verified.") from None
    except Exception:
        raise ReviewEvidenceError(
            ReviewEvidenceRefusal.ARTIFACTS_UNVERIFIED,
            "GitHub engine review publication could not be verified; no formal approval is inferred.",
        ) from None
