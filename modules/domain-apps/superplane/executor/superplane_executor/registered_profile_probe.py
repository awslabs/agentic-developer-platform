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
    profile_id=None,
):
    """Require fresh bound observations; workers retain their delivery checks."""
    unavailable = probe_registered_profiles(
        path,
        org_id,
        adp_org_id,
        binding,
        {},
        required_checks=required_checks,
        profile_id=profile_id,
    )
    if (
        not unavailable["profiles"]
        or not callable(inspect)
        or not isinstance(operation_id, str)
        or not operation_id
    ):
        return unavailable

    async def inspect_profile(selected_id):
        try:
            profile = installed_profile(path, org_id, adp_org_id, selected_id, binding)
            profile_digest = hashlib.sha256(
                json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            proof = await asyncio.wait_for(inspect(binding, selected_id, profile), 120)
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
                or proof["profile_id"] != selected_id
                or installed_profile(path, org_id, adp_org_id, selected_id, binding)
                != profile
                or checked_at.tzinfo is None
                or not now - timedelta(seconds=60) <= checked_at <= now
            ):
                return None
            result = probe_registered_profiles(
                path,
                org_id,
                adp_org_id,
                binding,
                proof["checks"],
                required_checks=required_checks,
                profile_id=selected_id,
            )
            return result
        except (
            TimeoutError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            PermissionError,
        ):
            return None

    # Discovery never uses one candidate's proof for a sibling region/profile.
    limit = asyncio.Semaphore(4)

    async def bounded(selected_id):
        async with limit:
            return await inspect_profile(selected_id)

    results = await asyncio.gather(
        *(bounded(value) for value in unavailable["profiles"])
    )
    ready = sorted(
        {
            profile
            for result in results
            if result is not None and result["available"]
            for profile in result["profiles"]
        }
    )
    if ready:
        return {"available": True, "profiles": ready, "missing": []}
    if len(results) == 1 and results[0] is not None:
        return results[0]
    return {
        **unavailable,
        "missing": sorted(
            {
                missing
                for result in results
                for missing in (result or unavailable)["missing"]
            }
        ),
    }
