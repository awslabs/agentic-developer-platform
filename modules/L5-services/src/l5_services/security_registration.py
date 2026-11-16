"""Use only the selected native space's observed source registration."""

import re
from datetime import UTC, datetime, timedelta


def bucket_name(value):
    """Security Agent returns a bucket name or ARN for the same native resource."""
    if not isinstance(value, str):
        return None
    name = value.removeprefix("arn:aws:s3:::")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", name) or ".." in name:
        return None
    return name


def observed_registration(resources, account_id):
    if not isinstance(resources, dict) or not isinstance(account_id, str):
        return None
    roles, buckets = resources.get("iamRoles"), resources.get("s3Buckets")
    if not isinstance(roles, list) or not isinstance(buckets, list) or len(roles) != 1 or len(buckets) != 1:
        return None
    role, bucket = roles[0], bucket_name(buckets[0])
    if (not isinstance(role, str) or bucket is None
            or not re.fullmatch(rf"arn:aws:iam::{re.escape(account_id)}:role/[A-Za-z0-9_+=,.@/-]+", role)):
        return None
    return {"service_role": role, "bucket": bucket}


def current_registration(binding, *, now=None):
    if (binding.state != "ready" or binding.gaps or not isinstance(binding.readiness, list)
            or not 1 <= len(binding.readiness) <= 3):
        return None
    recorded = binding.readiness[0]
    allowed = {"threat_model", "threat_model_outcome_unknown", "threat_model_selection_required", "continuum_integration"}
    extras = binding.readiness[1:]
    if any(not isinstance(item, dict) or item.get("kind") not in allowed for item in extras):
        return None
    if sum(item["kind"] == "continuum_integration" for item in extras) > 1 or sum(item["kind"] != "continuum_integration" for item in extras) > 1:
        return None
    if not isinstance(recorded, dict) or recorded.get("kind") != "code_review_source_registration":
        return None
    registration = recorded.get("registration")
    identity = binding.provider_identity or {}
    if (not isinstance(registration, dict) or set(registration) != {"service_role", "bucket"}
            or observed_registration({"iamRoles": [registration["service_role"]],
                                      "s3Buckets": [f'arn:aws:s3:::{registration["bucket"]}']},
                                     identity.get("account_id")) != registration):
        return None
    try:
        observed_at = datetime.fromisoformat(recorded["observed_at"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, TypeError, ValueError):
        return None
    now = now or datetime.now(UTC)
    if observed_at.tzinfo is None or not observed_at <= now < observed_at + timedelta(minutes=15):
        return None
    return registration


def current_model(binding, *, now=None):
    if current_registration(binding, now=now) is None:
        return None
    model = next((item for item in binding.readiness if item.get("kind") == "threat_model"), {})
    reference = model.get("native_model_ref") or {}
    space = binding.native_resource_ref or {}
    if (model.get("kind") != "threat_model" or not isinstance(reference, dict)
            or reference.get("record_type") != "threat_model"
            or not all(reference.get(field) == space.get(field) and reference.get(field)
                       for field in ("tenant_id", "project_id", "source_connection_id"))
            or not reference.get("record_id") or not reference.get("record_revision")):
        return None
    try:
        observed_at = datetime.fromisoformat(model["observed_at"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, TypeError, ValueError):
        return None
    now = now or datetime.now(UTC)
    if observed_at.tzinfo is None or not observed_at <= now < observed_at + timedelta(minutes=15):
        return None
    return reference


def current_continuum(binding, settings, *, now=None):
    if current_registration(binding, now=now) is None:
        return None
    rows = [item for item in binding.readiness if item.get("kind") == "continuum_integration"]
    if len(rows) != 1 or rows[0].get("selection") != settings.get("continuum"):
        return None
    try:
        observed = datetime.fromisoformat(rows[0]["observed_at"].replace("Z", "+00:00"))
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    now = now or datetime.now(UTC)
    if observed.tzinfo is None or not observed <= now < observed + timedelta(minutes=15):
        return None
    return rows[0]["selection"]
