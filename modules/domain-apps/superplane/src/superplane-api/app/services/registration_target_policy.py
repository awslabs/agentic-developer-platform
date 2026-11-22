"""Authorize existing targets from the installed native controller profile."""

from harness_jobs.identity import OperationRefused

from app.adapters.product_aws_session import refusal
from app.config import settings
from app.services.registered_profiles import (
    installed_profile,
    probe_registered_profiles,
)


def require_registered_target_policy(org_id, adp_org_id, operation_id, binding):
    from app.services.registered_dispatch import validate_registration_profile

    path = settings.superplane_controller_profiles_file
    observed = probe_registered_profiles(
        path, org_id, adp_org_id, binding, {}, required_checks=()
    )
    # This checks installer-owned target scope only. Runtime/provider readiness
    # remains mandatory in probe_registration_readiness before any write.
    if "installation" in observed["missing"]:
        raise refusal(503, "target_policy_unavailable", "Target policy is unavailable")
    if not observed["available"]:
        raise refusal(403, "target_policy_denied", "The target is not authorized")
    try:
        profile_id = observed["profiles"][0]
        profile = installed_profile(path, org_id, adp_org_id, profile_id, binding)
        regions = profile["plan"].get("regions", [])
        if binding["region"] not in {
            row["region"] if isinstance(row, dict) else row for row in regions
        }:
            raise ValueError("target region is outside installed profile")
        validate_registration_profile(
            org_id, operation_id, binding, profile_id, profile
        )
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OperationRefused):
        raise refusal(
            403, "target_policy_denied", "The target is not authorized"
        ) from None
