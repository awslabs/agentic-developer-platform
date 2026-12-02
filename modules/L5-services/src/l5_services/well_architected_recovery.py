"""Bounded readback of an original Well-Architected generation, never Start."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json


RECOVERY_SECONDS = 900


def _identity(run):
    return {
        "run_id": run.run_id,
        "configuration_revision": run.configuration_revision,
        "binding_generation": run.binding_generation,
        "profile_arn": run.admission["native_profile_ref"]["record_id"],
        "manifest_sha256": sha256(json.dumps(run.manifest, sort_keys=True,
                                               separators=(",", ":")).encode()).hexdigest(),
    }


def request_recovery(run, now):
    """Called only after the owner route verifies the original run and work."""
    return {**(run.monitoring or {}), "well_architected_recovery": {
        **_identity(run), "requested_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=RECOVERY_SECONDS)).isoformat(),
    }}


def readback_authority(run, kind, now):
    """A renewed grant applies only to the original, bounded readback window."""
    if recovery_deadline(run, kind, now) is not None:
        authority = ((run.monitoring or {}).get("well_architected_recovery") or {}).get("authorization")
        if (isinstance(authority, dict)
                and set(authority) == {"delegation_id", "delegation_version"}
                and isinstance(authority["delegation_id"], str) and authority["delegation_id"]
                and type(authority["delegation_version"]) is int and authority["delegation_version"] > 0):
            return authority
    admission = run.admission if isinstance(run.admission, dict) else {}
    return {key: admission.get(key) for key in ("delegation_id", "delegation_version")}


def recovery_deadline(run, kind, now):
    """Describe the read window; current consent/source/work checks remain required."""
    if (run.service_id != "well_architected" or kind not in {"reconcile", "poll", "collect"}
            or run.input.get("capability") != "architecture_review"
            or not (run.state in {"expired", "cancelled"}
                    or run.state == "collecting" and run.provider_state == "completed")
            or run.native_job_ref is None and kind != "reconcile"):
        return None
    try:
        identity = _identity(run)
        native = run.native_job_ref
        if native is not None and (
                not isinstance(native, dict)
                or native.get("profile_arn") != identity["profile_arn"]
                or native.get("tenant_id") != run.tenant_id
                or native.get("project_id") != run.project_id
                or not native.get("generation_id") or not native.get("name")):
            return None
        grace = run.admission["monitoring_policy"]["poll_grace_seconds"]
        if not isinstance(grace, int) or isinstance(grace, bool) or grace < 0:
            return None
        deadline = run.deadline_at.replace(tzinfo=run.deadline_at.tzinfo or UTC)
        automatic_until = deadline + timedelta(seconds=grace)
        if now < automatic_until:
            return automatic_until
        recovery = (run.monitoring or {}).get("well_architected_recovery")
        if not isinstance(recovery, dict) or any(recovery.get(k) != v for k, v in identity.items()):
            return None
        start = datetime.fromisoformat(recovery["requested_at"])
        end = datetime.fromisoformat(recovery["expires_at"])
        if (start.tzinfo is not None and end.tzinfo is not None
                and start <= now < end <= start + timedelta(seconds=RECOVERY_SECONDS)):
            return end
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        pass
    return None


def matches_original_attempt(run, attempt):
    """Allow reads only for the exact retained Start and its recorded outcome."""
    from l5_services.adapters.well_architected.generation import prepare_generation

    try:
        if (attempt is None or attempt.tenant_id != run.tenant_id or attempt.run_id != run.run_id
                or attempt.operation != "submit" or not attempt.prepared_request
                or attempt.input_hash != _identity(run)["manifest_sha256"]):
            return False
        if run.native_job_ref is None:
            if attempt.status not in {"prepared", "outcome_unknown"} or attempt.native_job_ref is not None:
                return False
        elif attempt.status != "accepted" or attempt.native_job_ref != run.native_job_ref:
            return False
        prepared = prepare_generation(run, attempt.attempt_id, now=attempt.started_at.replace(
            tzinfo=attempt.started_at.tzinfo or UTC))
        return (attempt.prepared_request == prepared.to_record()
                and (run.native_job_ref is None or all(run.native_job_ref.get(key) == value for key, value in {
                    "name": prepared.name, "profile_arn": prepared.profile_arn,
                    "tenant_id": prepared.tenant_id, "project_id": prepared.project_id,
                }.items())))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False
