"""Bounded runtime observation of an installed registered-target profile."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta

from superplane_contracts.registered_profiles import (
    RUNTIME_CHECKS,
    installed_profile,
    probe_registered_profiles,
)


async def probe_installed_adapter(
    path,
    org_id,
    adp_org_id,
    binding,
    inspect,
    *,
    operation_id,
    required_checks=RUNTIME_CHECKS,
):
    """Require fresh bound observations; workers retain their delivery checks."""
    unavailable = probe_registered_profiles(
        path, org_id, adp_org_id, binding, {}, required_checks=required_checks
    )
    if (
        not unavailable["profiles"]
        or not callable(inspect)
        or not isinstance(operation_id, str)
        or not operation_id
    ):
        return unavailable
    try:
        profile_id = unavailable["profiles"][0]
        profile = installed_profile(path, org_id, adp_org_id, profile_id, binding)
        profile_digest = hashlib.sha256(
            json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        proof = await asyncio.wait_for(inspect(binding, profile_id, profile), 120)
        checked_at = datetime.fromisoformat(proof["checked_at"])
        now = datetime.now(UTC)
        digest = hashlib.sha256(
            json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if (
            proof["version"] != 1
            or proof["binding_digest"] != digest
            or proof["profile_digest"] != profile_digest
            or proof["operation_id"] != operation_id
            or proof["profile_id"] != profile_id
            or installed_profile(path, org_id, adp_org_id, profile_id, binding)
            != profile
            or checked_at.tzinfo is None
            or not now - timedelta(seconds=60) <= checked_at <= now
        ):
            return unavailable
        checks = proof["checks"]
    except (
        TimeoutError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        PermissionError,
    ):
        return unavailable
    return probe_registered_profiles(
        path, org_id, adp_org_id, binding, checks, required_checks=required_checks
    )
