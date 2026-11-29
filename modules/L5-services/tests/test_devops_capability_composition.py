"""Multiple enabled capabilities retain investigation source and trigger checks."""

from copy import deepcopy

import pytest

from l5_services.devops_configuration import manual_investigation_selection


def settings():
    reference = {"tenant_id": "tenant", "project_id": "project", "source_connection_id": "aws",
                 "record_type": "environment", "record_id": "us-east-1", "record_revision": "version"}
    head = {**reference, "source_connection_id": "gitlab", "record_type": "repository_commit",
            "record_id": "31", "record_revision": "b" * 40}
    resource = {**reference, "record_type": "resource", "record_id": "selected-service"}
    manual = {"kind": "manual", "capability": "investigation", "enabled": True,
              "binding_id": "binding", "trigger_id": "investigate", "environment_ref": reference,
              "resource_refs": [resource], "telemetry_refs": []}
    return {
        "enabled": True, "classification": "internal",
        "capabilities": ["investigation", "release_readiness", "prevention"],
        "source_refs": [reference, {**head, "record_revision": "a" * 40}, head], "triggers": [],
        "limits": {"max_cost": "5", "currency": "USD", "deadline_seconds": 3600,
                   "max_provider_attempts": 1, "max_polls": 60, "concurrency": 1},
        "devops": {
            "space_mode": "adopt", "existing_space_id": "space", "hosting_connection_ref": {"record_id": "aws"},
            "accounts": [{"account_id": "123456789012", "environments": [{"environment_ref": reference, "resource_refs": [resource]}]}],
            "integrations": [], "prevention_enabled": False,
            "trigger_policies": [{"kind": "manual", "capability": "release_readiness", "enabled": True,
                                  "binding_id": "binding", "trigger_id": "review", "source_refs": [head]}, manual],
            "code_review": {"repository_ref": head, "provider": "gitlab", "registration_id": "service",
                            "association_id": "association", "native_endpoint": "https://gitlab.example.com",
                            "automatic_review": False, "verification_testing": True, "review_depth": "verification-testing"},
            "operational_review": {"mode": "read_only", "schedule_mode": "bounded_once"},
        },
    }


def test_combined_capabilities_validate_without_reordering_or_dropping_sources():
    value = settings()
    original = deepcopy(value)
    assert manual_investigation_selection(value) == value["devops"]["trigger_policies"][1]
    assert value == original


@pytest.mark.parametrize("change", [
    lambda v: v["source_refs"].pop(),
    lambda v: v["source_refs"].append({**v["source_refs"][0], "record_id": "unselected-environment"}),
    lambda v: v["capabilities"].append("prevention"),
    lambda v: v["capabilities"].append("unknown-capability"),
    lambda v: v["devops"]["trigger_policies"][1].update(resource_refs=[]),
    lambda v: v["devops"].update(prevention_enabled=True),
    lambda v: v["devops"]["code_review"].update(automatic_review=True),
])
def test_additive_capabilities_do_not_hide_unapproved_sources_or_automation(change):
    value = settings()
    change(value)
    with pytest.raises(ValueError):
        manual_investigation_selection(value)
