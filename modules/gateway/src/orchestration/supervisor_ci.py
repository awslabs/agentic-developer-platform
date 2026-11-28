"""Read-only CI diagnostics for the supervisor of any provider-bound flow."""

import asyncio
from types import SimpleNamespace

import httpx

from .ci_failure_evidence import failure_details, failure_excerpt, redact_details
from .review_cycle import CycleBlockedError

MAX_FAILED_JOBS = 3


async def gitlab_failures(api, binding, change):
    head = change["sha"]
    if head != binding.head_sha:
        return dict(status="unavailable", reason="binding_head_changed")
    candidate = change.get("head_pipeline") or {}
    if not candidate.get("id"):
        return dict(status="unavailable", reason="no_head_pipeline")
    pipeline = await api.pipeline(candidate["id"], head)
    jobs = await api.jobs(pipeline)
    failed = [job for job in jobs if job.get("status") == "failed"]

    async def read_job(job):
        evidence = dict(
            job_id=job["id"], name=redact_details(str(job.get("name", "")), limit=200), status=job["status"], allow_failure=job["allow_failure"]
        )
        try:
            evidence.update(await api.job_trace(job["id"]))
            evidence["details_source"] = "job_log"
        except (CycleBlockedError, TimeoutError, httpx.HTTPError) as error:
            evidence.update(details_source="unavailable", reason="job_log_unavailable")
            if isinstance(error, CycleBlockedError):
                evidence["reason"] = error.reason
        return evidence

    results = await asyncio.gather(*(read_job(job) for job in failed[:MAX_FAILED_JOBS]))
    current = await api.merge_request(binding.pr_number)
    if current["sha"] != head or (current.get("head_pipeline") or {}).get("id") != pipeline["id"]:
        return dict(status="unavailable", reason="pipeline_changed_during_inspection")
    current_jobs = await api.jobs(pipeline)
    if sorted((j["id"], j.get("status")) for j in current_jobs) != sorted((j["id"], j.get("status")) for j in jobs):
        return dict(status="unavailable", reason="jobs_changed_during_inspection")
    return dict(
        status="observed",
        head_sha=head,
        pipeline_id=pipeline["id"],
        pipeline_status=pipeline.get("status"),
        failed_jobs=results,
        omitted_failed_jobs=max(0, len(failed) - MAX_FAILED_JOBS),
    )


async def github_failures(api, binding, head, checks):
    if head != binding.head_sha:
        return dict(status="unavailable", reason="binding_head_changed")
    failed = [c for c in checks if c.get("conclusion") in {"failure", "timed_out", "action_required"}]
    token = await api.token(binding)

    async def get(path, *, kind):
        return (await api.request(binding, "GET", path, max_bytes=2 * 1024 * 1024)).json()

    results = []
    async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
        observer = SimpleNamespace(get=get, client=client, headers={"Authorization": f"Bearer {token}"})
        for check in failed[:MAX_FAILED_JOBS]:
            if check.get("head_sha") != head or type(check.get("id")) is not int:
                return dict(status="unavailable", reason="check_head_changed")
            detail = await failure_details(observer, binding.repo, check, head)
            detail["details"] = failure_excerpt(detail["details"], limit=1700)
            results.append(dict(check_id=check["id"], name=redact_details(str(check.get("name", "")), limit=200), **detail))
    current = (await api.request(binding, "GET", f"/repos/{binding.repo}/pulls/{binding.pr_number}")).json()
    if current.get("head", {}).get("sha") != head:
        return dict(status="unavailable", reason="head_changed_during_inspection")
    latest = (await api.request(binding, "GET", f"/repos/{binding.repo}/commits/{head}/check-runs", params={"per_page": 100})).json()

    def signature(rows):
        return sorted((c["id"], c.get("status"), c.get("conclusion")) for c in rows)

    if signature(latest.get("check_runs", [])) != signature(checks):
        return dict(status="unavailable", reason="checks_changed_during_inspection")
    return dict(status="observed", head_sha=head, failed_jobs=results, omitted_failed_jobs=max(0, len(failed) - MAX_FAILED_JOBS))


async def bounded_ci(operation):
    """A provider outage must not hide the ordinary PR summary or hang a check."""
    try:
        return await asyncio.wait_for(operation, timeout=20)
    except (CycleBlockedError, TimeoutError, httpx.HTTPError):
        return dict(status="unavailable", reason="ci_evidence_unavailable")
