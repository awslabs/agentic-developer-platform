"""Use only the selected native space's observed source registration."""

import re
from datetime import UTC, datetime, timedelta


def observed_registration(resources, account_id):
    if not isinstance(resources, dict) or not isinstance(account_id, str):
        return None
    roles, buckets = resources.get("iamRoles"), resources.get("s3Buckets")
    if not isinstance(roles, list) or not isinstance(buckets, list) or len(roles) != 1 or len(buckets) != 1:
        return None
    role, bucket_arn = roles[0], buckets[0]
    if (not isinstance(role, str) or not isinstance(bucket_arn, str)
            or not re.fullmatch(rf"arn:aws:iam::{re.escape(account_id)}:role/[A-Za-z0-9_+=,.@/-]+", role)
            or not re.fullmatch(r"arn:aws:s3:::[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket_arn)
            or ".." in bucket_arn):
        return None
    return {"service_role": role, "bucket": bucket_arn.removeprefix("arn:aws:s3:::")}


def current_registration(binding, *, now=None):
    if binding.state != "ready" or binding.gaps or len(binding.readiness or []) != 1:
        return None
    recorded = binding.readiness[0]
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
