"""A known native job is distinct from permission to publish its source results."""

from datetime import UTC, datetime
from hashlib import sha256
import json


FIELD = "continuum_result_eligibility"
WORK_FIELD = "continuum_work_quiescence"
FINDING_STATES = {"SUBMITTED", "VALIDATING", "CONFIRMED", "DISCARDED"}
ISSUE_STATES = {"CREATED", "IN_PROGRESS", "COMPLETED", "FAILED"}


def is_continuum(run):
    return run.service_id == "security" and run.input.get("capability") == "vulnerability_remediation"


def manifest_digest(run):
    return sha256(json.dumps(run.manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_eligibility(run, native, value, *, now=None):
    if (not isinstance(value, dict)
            or set(value) != {"state", "code", "observed_at", "native_job_ref", "manifest_sha256"}
            or value.get("state") not in {"verified", "rejected", "unknown"}
            or value.get("code") not in {"continuum_source_verified", "continuum_context_unselected",
                                         "continuum_archive_unverified", "continuum_source_readback_unavailable"}
            or value.get("native_job_ref") != native or not native
            or value.get("manifest_sha256") != manifest_digest(run)):
        raise ValueError("Continuum result eligibility does not match the sealed native run")
    try:
        instant = datetime.fromisoformat(value["observed_at"].replace("Z", "+00:00"))
        admitted = datetime.fromisoformat(run.admission["admitted_at"].replace("Z", "+00:00"))
        if instant.tzinfo is None or admitted.tzinfo is None or not admitted <= instant <= (now or datetime.now(UTC)):
            raise ValueError
    except (KeyError, AttributeError, TypeError, ValueError):
        raise ValueError("Continuum result eligibility observation is unverified") from None
    expected = {"verified": {"continuum_source_verified"},
                "rejected": {"continuum_context_unselected", "continuum_archive_unverified"},
                "unknown": {"continuum_source_readback_unavailable"}}
    if value["code"] not in expected[value["state"]]:
        raise ValueError("Continuum result eligibility classification is inconsistent")
    return value


def merge_eligibility(run, native, current, *, now=None):
    """A definite rejection cannot be undone by later restoring mutable inputs."""
    previous = (getattr(run, "monitoring", None) or {}).get(FIELD)
    if previous is not None:
        validate_eligibility(run, native, previous, now=now)
        if previous["state"] == "rejected":
            return previous
    return validate_eligibility(run, native, current, now=now)


def require_result_eligibility(run, collected, *, now=None):
    if not is_continuum(run):
        return
    native = run.native_job_ref
    previous = validate_eligibility(run, native, (getattr(run, "monitoring", None) or {}).get(FIELD), now=now)
    current = validate_eligibility(run, native, collected.get("result_eligibility"), now=now)
    if (collected.get("native_job_ref") != native
            or previous["state"] != "verified" or current["state"] != "verified"):
        raise ValueError("Continuum results require current and persisted verified source eligibility")
    for work in ((getattr(run, "monitoring", None) or {}).get(WORK_FIELD), collected.get("work_quiescence")):
        if (validate_quiescence(run, native, work, now=now)["state"] != "settled"
                or work["scan_status"] != "SUCCEEDED"):
            raise ValueError("Continuum results require settled scan and remediation work")


def validate_quiescence(run, native, value, *, now=None):
    fields = {"state", "code", "observed_at", "native_job_ref", "manifest_sha256", "scan_status",
              "inventory_complete", "finding_counts", "issue_counts"}
    codes = {"settled": {"continuum_work_settled"}, "pending": {"continuum_work_pending"},
             "unknown": {"continuum_work_scope_pending", "continuum_work_readback_unavailable",
                         "continuum_work_inventory_unverified"}}
    if (not isinstance(value, dict) or set(value) != fields or value.get("state") not in codes
            or value.get("code") not in codes[value["state"]]
            or value.get("native_job_ref") != native or not native
            or value.get("manifest_sha256") != manifest_digest(run)
            or not isinstance(value.get("scan_status"), str)
            or type(value.get("inventory_complete")) is not bool):
        raise ValueError("Continuum work evidence does not match the sealed native run")
    try:
        instant = datetime.fromisoformat(value["observed_at"].replace("Z", "+00:00"))
        admitted = datetime.fromisoformat(run.admission["admitted_at"].replace("Z", "+00:00"))
        if instant.tzinfo is None or admitted.tzinfo is None or not admitted <= instant <= (now or datetime.now(UTC)):
            raise ValueError
    except (KeyError, AttributeError, TypeError, ValueError):
        raise ValueError("Continuum work observation time is unverified") from None
    for field, statuses in (("finding_counts", FINDING_STATES), ("issue_counts", ISSUE_STATES)):
        counts = value[field]
        if value["inventory_complete"]:
            if (not isinstance(counts, dict) or set(counts) != statuses
                    or any(type(count) is not int or count < 0 for count in counts.values())):
                raise ValueError("Continuum work inventory counts are unverified")
        elif counts is not None:
            raise ValueError("Continuum incomplete inventories cannot claim counts")
    if value["state"] == "settled" and (
            value["scan_status"] not in {"SUCCEEDED", "FAILED"} or not value["inventory_complete"]
            or value["finding_counts"]["SUBMITTED"] or value["finding_counts"]["VALIDATING"]
            or value["issue_counts"]["CREATED"] or value["issue_counts"]["IN_PROGRESS"]):
        raise ValueError("Continuum terminal scan has unresolved follow-on work")
    return value


def work_outcome(work):
    if work["state"] == "settled":
        return "completed" if work["scan_status"] == "SUCCEEDED" else "failed"
    return "running" if work["state"] == "pending" else "unknown"


def eligibility_error(verdict):
    return {"code": verdict["code"], "message": (
        "AWS job status is known, but its source failed ADP validation. No assessment result or findings will be published."
        if verdict["state"] == "rejected" else
        "AWS job status is known, but source validation is unavailable. ADP will retry reads before collecting results.")}


async def require_publication_eligibility(sessions, publication, *, now=None):
    """Resolve authoritative result/run lineage before any Security publication IO."""
    from l5_services.models.evidence import AssessmentResult
    from l5_services.models.run import Run

    async with sessions() as session:
        assessment = await session.get(AssessmentResult, (publication.tenant_id, publication.result_id))
        run = await session.get(Run, (publication.tenant_id, assessment.run_id)) if assessment is not None else None
        security_payload = publication.payload.get("kind") in {None, "security_result"}
        # Other service clients keep their own established lineage validation.
        if not security_payload and (run is None or not is_continuum(run)):
            return
        if (assessment is None or assessment.version != publication.result_version
                or assessment.run_id != publication.payload.get("run_id")):
            raise ValueError("publication result lineage is unverified")
        scope = publication.payload.get("scope") or {}
        if (run is None or (run.admission or {}).get("scope") != scope
                or any(scope.get(field) != getattr(run, field) for field in ("tenant_id", "product_id", "project_id"))):
            raise ValueError("publication Product lineage is unverified")
        if is_continuum(run):
            reference = publication.payload.get("result_ref") or {}
            if (reference != {"tenant_id": run.tenant_id, "project_id": run.project_id,
                    "source_connection_id": "l5-security", "record_type": "security_result",
                    "record_id": assessment.result_id, "record_revision": str(assessment.version)}
                    or publication.payload.get("native_job_ref") != run.native_job_ref):
                raise ValueError("publication copied result lineage is unverified")
            require_result_eligibility(run, assessment.payload, now=now)


def observation_transition(run, native, observation, *, now, due_at, collecting=False, result=None):
    if (not isinstance(observation, dict) or observation.get("native_job_ref") != native
            or observation.get("outcome") not in {"running", "completed", "failed", "unknown"}):
        raise ValueError("Continuum observation does not match its native job")
    verdict = merge_eligibility(run, native, observation.get("result_eligibility"), now=now)
    work = validate_quiescence(run, native, observation.get("work_quiescence"), now=now)
    observed = {**observation, "result_eligibility": verdict}
    outcome = observation["outcome"]
    if outcome != work_outcome(work) or observation.get("native_status") != work["scan_status"]:
        raise ValueError("Continuum outcome differs from scan and follow-on work")
    answer = {"observation": observed, "provider_state": outcome}
    if verdict["state"] != "verified":
        answer["poll_error"] = eligibility_error(verdict)
    if outcome == "failed" or outcome == "completed" and verdict["state"] == "rejected":
        return {**answer, "state": "failed"}
    if outcome == "completed":
        if verdict["state"] == "unknown":
            return {**answer, "state": "collecting", "next_kind": "poll", "due_at": due_at}
        if result is not None:
            require_result_eligibility(run, result, now=now)
            return {**answer, "state": "succeeded" if result.get("coverage") == "complete" else "partial", "result": result}
        return {**answer, "state": "collecting", "next_kind": "collect", "due_at": now}
    if work["state"] == "unknown" and verdict["state"] == "verified":
        answer["poll_error"] = {"code": work["code"]}
    return {**answer, "state": "collecting" if collecting else "running", "next_kind": "poll", "due_at": due_at}
