from copy import deepcopy
from decimal import Decimal

import pytest

from src.agentauth.task_repository_policy import freeze_repository, require_current_repository

BINDING = {"provider": "github", "connection_id": "installation:123", "repository_id": "456", "repository": "org/repo", "base_branch": "main"}


@pytest.mark.parametrize("field", ["timeout_seconds", "memory_mb", "cpus", "max_output_bytes"])
@pytest.mark.parametrize(
    "value",
    [True, "1", 1.0, Decimal("1.5"), Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity"), Decimal("0"), Decimal("100000")],
)
def test_stored_validation_limits_preserve_strict_integer_type_and_bounds(field, value):
    check = {"name": "unit", "image": "sha256:" + "a" * 64, "argv": ["true"], field: value}
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "application"}, {"repositories": {"application": {**BINDING, "validation_checks": [check]}}})


def test_selection_is_explicit_and_snapshot_is_independent_of_policy():
    policy = {"repositories": {"application": deepcopy(BINDING)}}
    assert freeze_repository({}, policy) is None
    frozen = freeze_repository({"repository_binding": "application"}, policy)
    assert frozen == {"alias": "application", "binding": BINDING}
    require_current_repository(frozen, policy)
    policy["repositories"]["application"]["repository_id"] = "789"
    with pytest.raises(ValueError):
        require_current_repository(frozen, policy)
    assert frozen["binding"]["repository_id"] == "456"


@pytest.mark.parametrize("selector", ["unknown", "https://github.com/org/repo", BINDING, ["application"]])
def test_task_cannot_supply_repository_authority(selector):
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": selector}, {"repositories": {"application": BINDING}})


@pytest.mark.parametrize(
    "overrides",
    [
        {"base_branch": "../main"},
        {"base_branch": "main.lock"},
        {"base_branch": "refs//main"},
        {"base_branch": "main@{1}"},
        {"repository": "org/../repo"},
        {"repository_id": "*"},
        {"token": "forbidden"},
        {"provider": "arbitrary"},
    ],
)
def test_invalid_repository_binding_cannot_be_frozen(overrides):
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "application"}, {"repositories": {"application": {**BINDING, **overrides}}})


def test_validation_checks_are_frozen_from_policy_and_changes_revoke_them():
    check = {"name": "unit", "image": "sha256:" + "a" * 64, "argv": ["python", "-m", "pytest"]}
    policy = {"repositories": {"application": {**BINDING, "validation_checks": [check]}}}
    frozen = freeze_repository({"repository_binding": "application", "validation_checks": [{"argv": ["untrusted"]}]}, policy)
    admitted = frozen["binding"]["validation_checks"][0]
    assert admitted["argv"] == ["python", "-m", "pytest"]
    assert admitted["max_output_bytes"] == 16384
    require_current_repository(frozen, policy)
    check["argv"] = ["different"]
    with pytest.raises(ValueError):
        require_current_repository(frozen, policy)
    assert admitted["argv"] == ["python", "-m", "pytest"]


@pytest.mark.parametrize(
    "override",
    [
        {"image": "python:latest"},
        {"cpus": True},
        {"timeout_seconds": 0},
        {"max_output_bytes": 32768},
        {"argv": ["a\x00b"]},
        {"argv": []},
        {"argv": ["a" * 4096] * 5},
        {"volumes": ["/:/host"]},
    ],
)
def test_validation_policy_rejects_unbounded_or_untrusted_execution_fields(override):
    check = {"name": "unit", "image": "sha256:" + "a" * 64, "argv": ["true"], **override}
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "application"}, {"repositories": {"application": {**BINDING, "validation_checks": [check]}}})


def test_duplicate_named_checks_are_rejected():
    check = {"name": "unit", "image": "sha256:" + "a" * 64, "argv": ["true"]}
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "application"}, {"repositories": {"application": {**BINDING, "validation_checks": [check, check]}}})


@pytest.mark.parametrize(
    "image",
    [
        "registry.example/checks@sha256:" + "a" * 64,
        "879318057152.dkr.ecr.us-east-1.amazonaws.com/adp/checks@sha256:" + "b" * 64,
    ],
)
def test_registry_digest_checks_are_frozen_without_rewriting_identity(image):
    check = {"name": "unit", "image": image, "argv": ["/checks/unit"]}
    frozen = freeze_repository(
        {"repository_binding": "application"},
        {
            "repositories": {"application": {**BINDING, "validation_checks": [check]}},
        },
    )
    assert frozen["binding"]["validation_checks"][0]["image"] == image


@pytest.mark.parametrize(
    "image",
    [
        "registry.example/checks:latest",
        "registry.example/checks:tag@sha256:" + "a" * 64,
        "https://registry.example/checks@sha256:" + "a" * 64,
        "user:password@registry.example/checks@sha256:" + "a" * 64,
        "registry.example/../checks@sha256:" + "a" * 64,
    ],
)
def test_mutable_or_credential_bearing_check_images_are_refused(image):
    check = {"name": "unit", "image": image, "argv": ["/checks/unit"]}
    with pytest.raises(ValueError):
        freeze_repository(
            {"repository_binding": "application"},
            {
                "repositories": {"application": {**BINDING, "validation_checks": [check]}},
            },
        )


def remediation_binding():
    import hashlib

    criteria = ["Existing compatibility regressions pass.", "Vulnerability regression checks pass."]
    return {
        **BINDING,
        "validation_checks": [{"name": "regression", "image": "sha256:" + "a" * 64, "argv": ["/opt/adp-checks/regression"]}],
        "acceptance_checks": {hashlib.sha256(f"{index}\0{text}".encode()).hexdigest(): "regression" for index, text in enumerate(criteria)},
        "remediation_defaults": {"acceptance_criteria": criteria, "review_constraints": ["Keep the existing protocol."]},
    }


def test_remediation_defaults_preserve_exact_existing_acceptance_mapping():
    from src.agentauth.task_completion_service import required_acceptance

    binding = remediation_binding()
    frozen = freeze_repository({"repository_binding": "app"}, {"repositories": {"app": binding}})["binding"]
    assert frozen["remediation_defaults"] == binding["remediation_defaults"]
    assert required_acceptance(frozen, frozen["remediation_defaults"]["acceptance_criteria"]) == binding["acceptance_checks"]
    assert "remediation_defaults" not in freeze_repository({"repository_binding": "app"}, {"repositories": {"app": BINDING}})["binding"]


@pytest.mark.parametrize("change", ["criterion", "order", "mapping", "entrypoint", "blank", "extra", "oversized"])
def test_remediation_defaults_cannot_invent_or_weaken_approved_checks(change):
    binding = remediation_binding()
    defaults = binding["remediation_defaults"]
    if change == "criterion":
        defaults["acceptance_criteria"][0] = "A different claim."
    elif change == "order":
        defaults["acceptance_criteria"].reverse()
    elif change == "mapping":
        binding["acceptance_checks"] = {}
    elif change == "entrypoint":
        binding["validation_checks"][0]["argv"] = ["python", "repo_check.py"]
    elif change == "blank":
        defaults["review_constraints"] = ["   "]
    elif change == "extra":
        defaults["approval"] = True
    elif change == "oversized":
        defaults["review_constraints"] = ["x" * 2001]
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "app"}, {"repositories": {"app": binding}})


def test_remediation_merge_is_explicit_standing_authority_and_preserves_old_grant_digests():
    old = freeze_repository({"repository_binding": "app"}, {"repositories": {"app": BINDING}})
    assert "remediation_auto_merge" not in old["binding"]
    assert freeze_repository({"repository_binding": "app"}, {"repositories": {"app": {**BINDING, "remediation_auto_merge": False}}}) == old
    policy = {"repositories": {"app": {**BINDING, "remediation_auto_merge": True}}}
    enrolled = freeze_repository({"repository_binding": "app"}, policy)
    assert enrolled["binding"]["remediation_auto_merge"] is True
    with pytest.raises(ValueError):
        require_current_repository(old, policy)
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "app"}, {"repositories": {"app": {**BINDING, "remediation_auto_merge": "true"}}})
