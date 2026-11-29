"""Code-review pins cannot widen or invalidate the exact workload environment."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.auth.l5_devops_resource_scope import current_resource_environment


def selection():
    environment = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "aws",
        "record_type": "environment",
        "record_id": "us-east-1",
        "record_revision": "credential-version",
    }
    base = {**environment, "source_connection_id": "repository", "record_type": "repository_commit", "record_id": "16", "record_revision": "a" * 40}
    head = {**base, "record_revision": "b" * 40}
    settings = {
        "capabilities": ["release_readiness", "prevention", "investigation"],
        "source_refs": [head, environment, base],
        "devops": {
            "region": "us-east-1",
            "hosting_connection_ref": {**environment, "record_type": "connection", "record_id": "aws"},
            "accounts": [{"account_id": "123456789012", "environments": [{"environment_ref": environment}]}],
            "operational_review": {"mode": "read_only", "schedule_mode": "bounded_once"},
            "code_review": {
                "repository_ref": head,
                "provider": "gitlab",
                "registration_id": "registration",
                "association_id": "association",
                "native_endpoint": "https://gitlab.example",
                "automatic_review": False,
                "verification_testing": True,
                "review_depth": "verification-testing",
            },
            "trigger_policies": [
                {
                    "kind": "manual",
                    "capability": "release_readiness",
                    "enabled": True,
                    "source_refs": [head],
                    "binding_id": "binding",
                    "trigger_id": "review",
                }
            ],
        },
    }
    binding = SimpleNamespace(
        installation_id=None,
        credential_id="aws",
        kind="environment",
        native_id="us-east-1",
        observed={"source_revision": "credential-version"},
        desired={},
    )
    return settings, binding


@pytest.mark.parametrize("change", ["valid", "extra_source", "duplicate_environment", "different_head", "missing_policy", "changed_environment"])
async def test_only_exact_review_sources_are_projected_before_native_environment_authority(change):
    settings, binding = selection()
    before = deepcopy(settings)
    if change == "extra_source":
        settings["source_refs"].append({**settings["source_refs"][0], "record_id": "foreign"})
    elif change == "duplicate_environment":
        settings["source_refs"].append(deepcopy(settings["source_refs"][1]))
    elif change == "different_head":
        settings["devops"]["code_review"]["repository_ref"] = {**settings["source_refs"][0], "record_revision": "c" * 40}
    elif change == "missing_policy":
        del settings["devops"]["code_review"]
    elif change == "changed_environment":
        binding.observed = {"source_revision": "changed-version"}
    db = SimpleNamespace(scalar=AsyncMock(return_value=binding))
    assert await current_resource_environment(db, tenant_id="tenant", project_id="project", settings=settings) is (change == "valid")
    if change == "valid":
        assert settings == before
    elif change != "changed_environment":
        db.scalar.assert_not_awaited()
