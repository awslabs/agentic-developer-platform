"""Bounded GitLab API access for artifacts owned by an accepted delivery flow."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime

import httpx
from starlette.concurrency import run_in_threadpool

from src.agentauth.gitlab_execution import project_credential, resolve_project
from src.agentauth.root_bindings import root_bindings
from src.shared.database import get_session_factory

from .models import OrchestrationFlow
from .repository_connection import RepositoryConnection
from .review_cycle import CycleBlockedError

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_PAGES = 20


class GitlabFlowClient:
    def __init__(self, binding, credential, *, client=None, headers=None):
        self.binding, self.credential = binding, credential
        self.client = client
        self.headers = headers if headers is not None else {"PRIVATE-TOKEN": credential["token"]}
        self.root = f"{binding.provider_instance}/api/v4/projects/{binding.provider_repository_id}"
        self.observations = []

    @classmethod
    async def for_binding(cls, binding, *, client=None):
        try:
            connection = RepositoryConnection(provider="gitlab", instance=binding.provider_instance, project_id=binding.provider_repository_id)
            if getattr(binding, "provider", None) != "gitlab" or binding.installation_id is not None:
                raise ValueError()
            async with get_session_factory()() as session:
                flow = await session.get(OrchestrationFlow, binding.flow_id)
                if flow is None or flow.org_id != binding.org_id or not flow.product_id or not flow.project_id:
                    raise ValueError()
                matches = [
                    item
                    for item in root_bindings()
                    if item.source == "gitlab"
                    and item.tenant_id == binding.org_id
                    and item.instance == connection.instance
                    and item.project_id == connection.project_id
                    and item.product_id == flow.product_id
                    and item.adp_project_id == flow.project_id
                    and item.repo == binding.repo
                ]
                if len(matches) != 1:
                    raise ValueError()
                registration = matches[0]
                await resolve_project(session, registration, lock=False)
            credential = await run_in_threadpool(
                project_credential, {**registration.model_dump(mode="json"), "issue": getattr(binding, "issue_number", getattr(binding, "issue", 0))}
            )
            return cls(binding, credential, client=client)
        except Exception:
            raise CycleBlockedError("gitlab_repository_authority_unavailable") from None

    async def request(self, method, path, *, body=None, params=None, absent=False, _trace=False):
        if _trace and (method != "GET" or not re.fullmatch(r"/jobs/[1-9][0-9]*/trace", path)):
            raise CycleBlockedError("gitlab_provider_path_invalid")
        if (
            not path.startswith("/")
            or path.startswith("//")
            or "\\" in path
            or "?" in path
            or "#" in path
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            raise CycleBlockedError("gitlab_provider_path_invalid")
        owned = self.client is None
        client = self.client or httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False)
        try:
            async with client.stream(method, self.root + path, params=params, json=body, headers=self.headers, follow_redirects=False) as response:
                if response.status_code not in (200, 201, 204) and not (absent and method == "GET" and response.status_code == 404):
                    code = "gitlab_access_denied" if response.status_code in (401, 403) else "gitlab_provider_unavailable"
                    raise CycleBlockedError(code)
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > (2 * 1024 * 1024 if _trace else MAX_RESPONSE_BYTES):
                        raise CycleBlockedError("gitlab_provider_response_limit")
                if method == "GET":
                    self.observations.append(
                        {"url": str(response.url), "observed_at": datetime.now(UTC), "payload_sha256": hashlib.sha256(raw).hexdigest()}
                    )
                if _trace:
                    from .ci_failure_evidence import failure_excerpt, redact_details

                    # Keep the bounded tail, where CI normally emits its failure,
                    # and redact before reducing it to a model-sized excerpt.
                    clean = redact_details(raw[-256 * 1024 :].decode("utf-8", errors="replace"), token=self.credential["token"], limit=256 * 1024)
                    return dict(details=failure_excerpt(clean, limit=1700), truncated=len(raw) > 1700), response.headers
                return (None if response.status_code == 404 else json.loads(raw) if raw else None), response.headers
        except CycleBlockedError:
            raise
        except Exception:
            if method != "GET":
                from src.agentauth.github_provider import ProviderUnavailableError

                raise ProviderUnavailableError("GitLab mutation outcome requires reconciliation") from None
            raise CycleBlockedError("gitlab_provider_unavailable") from None
        finally:
            if owned:
                await client.aclose()

    async def get(self, path, *, params=None, absent=False):
        value, _ = await self.request("GET", path, params=params, absent=absent)
        return value

    async def job_trace(self, identifier):
        """Read only a provider-selected job; never persist or return raw traces."""
        import asyncio

        if type(identifier) is not int or identifier < 1:
            raise CycleBlockedError("gitlab_job_identity_changed")
        value, _ = await asyncio.wait_for(self.request("GET", f"/jobs/{identifier}/trace", _trace=True), timeout=20)
        return value

    async def pages(self, path, *, params=None):
        result = []
        for page in range(1, MAX_PAGES + 1):
            values, headers = await self.request("GET", path, params={**(params or {}), "per_page": 100, "page": page})
            if not isinstance(values, list) or len(values) > 100:
                raise CycleBlockedError("gitlab_provider_listing_invalid")
            result.extend(values)
            next_page = headers.get("x-next-page", "")
            if not next_page and len(values) < 100:
                return result
            if next_page and next_page != str(page + 1):
                raise CycleBlockedError("gitlab_provider_listing_incomplete")
        raise CycleBlockedError("gitlab_provider_listing_incomplete")

    async def merge_request(self, number):
        if type(number) is not int or number < 1:
            raise CycleBlockedError("gitlab_merge_request_invalid")
        value = await self.get(f"/merge_requests/{number}")
        if (
            not isinstance(value, dict)
            or value.get("iid") != number
            or type(value.get("id")) is not int
            or value["id"] <= 0
            or value.get("state") not in {"opened", "closed", "merged"}
            or any(value.get(key) != self.binding.provider_repository_id for key in ("project_id", "source_project_id", "target_project_id"))
            or not re.fullmatch(r"[a-f0-9]{40}", str(value.get("sha", "")))
            or not value.get("source_branch")
            or not value.get("target_branch")
            or value.get("web_url") != f"{self.binding.provider_instance}/{self.binding.repo}/-/merge_requests/{number}"
        ):
            raise CycleBlockedError("gitlab_merge_request_identity_changed")
        return value

    async def pipeline(self, identifier, head_sha):
        if type(identifier) is not int or identifier < 1:
            raise CycleBlockedError("gitlab_pipeline_invalid")
        value = await self.get(f"/pipelines/{identifier}")
        if (
            not isinstance(value, dict)
            or value.get("id") != identifier
            or value.get("project_id") != self.binding.provider_repository_id
            or value.get("sha") != head_sha
        ):
            raise CycleBlockedError("gitlab_pipeline_identity_changed")
        return value

    async def jobs(self, pipeline):
        jobs = await self.pages(f"/pipelines/{pipeline['id']}/jobs", params={"include_retried": "false"})
        for job in jobs:
            if (
                not isinstance(job, dict)
                or type(job.get("id")) is not int
                or job["id"] < 1
                or (job.get("pipeline") or {}).get("id") != pipeline["id"]
                or (job.get("commit") or {}).get("id") != pipeline["sha"]
                or type(job.get("allow_failure")) is not bool
            ):
                raise CycleBlockedError("gitlab_job_identity_changed")
        return jobs


async def verify_review_publication(binding, result):
    """Independently resolve a GitLab engine verdict's native publication."""
    from .review_evidence import ReviewEvidenceError, ReviewEvidenceRefusal

    if result.publication.outcome.value != "engine-recorded":
        return
    try:
        reference = re.fullmatch(r"gitlab-note:([1-9][0-9]*):([1-9][0-9]*)", result.publication.reference or "")
        if not reference or int(reference[1]) != binding.pr_number:
            raise ValueError()
        api = await GitlabFlowClient.for_binding(binding)
        note = await api.get(f"/merge_requests/{binding.pr_number}/notes/{reference[2]}")
        marker = hashlib.sha256(
            json.dumps(
                [
                    result.lineage.reviewer_run_id,
                    result.subject.reviewed_head_sha,
                    result.verdict.value,
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        # The credential is for the registered project bot. Resolve that identity
        # from the deployment binding; never accept a caller's own actor ID.
        registrations = [
            item
            for item in root_bindings()
            if item.source == "gitlab"
            and item.tenant_id == binding.org_id
            and item.instance == binding.provider_instance
            and item.project_id == binding.provider_repository_id
        ]
        if (
            len(registrations) != 1
            or note.get("id") != int(reference[2])
            or note.get("system") is not False
            or (note.get("author") or {}).get("id") != registrations[0].agent_user_id
            or f"<!-- adp-flow-review:{marker} -->" not in note.get("body", "")
        ):
            raise ValueError()
    except Exception:
        raise ReviewEvidenceError(ReviewEvidenceRefusal.ARTIFACTS_UNVERIFIED, "GitLab review publication could not be verified.") from None
