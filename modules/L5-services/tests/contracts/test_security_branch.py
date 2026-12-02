"""Runtime and published clients agree on immutable Security branch proofs."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from l5_services.continuum_target import branch_selection, valid_branch
from l5_services.run_input import RunInput
from pydantic import ValidationError

SCHEMA = json.loads((Path(__file__).resolve().parents[4] / "docs/l5-services/contracts/v1/schemas.json").read_text())
SOURCE = dict(tenant_id="tenant", project_id="project", source_connection_id="git", record_type="repository_commit",
              record_id="123", record_revision="b" * 40)
SELECTOR = {**SOURCE, "record_type": "repository_branch", "record_revision": "release/current"}
REQUEST = dict(service_id="security", configuration_revision=1, binding_id="binding", capability="vulnerability_remediation",
               sources=[SOURCE], continuum_target={"target_id": "00000000-0000-5000-8000-000000000001", "target_sha256": "a" * 64})


@pytest.mark.parametrize("change", ["valid", "no-service", "code-review", "null", "bad-hash", "bad-id", "extra-field", "with-verification", "threat-model"])
def test_runtime_and_contract_accept_same_target_proof(change):
    request = deepcopy(REQUEST)
    if change == "no-service":
        request.pop("service_id")
    elif change == "code-review":
        request["capability"] = "code_review"
    elif change == "null":
        request["continuum_target"] = None
    elif change == "bad-hash":
        request["continuum_target"]["target_sha256"] = "A" * 64
    elif change == "bad-id":
        request["continuum_target"]["target_id"] = "-" * 36
    elif change == "extra-field":
        request["continuum_target"]["source_ref"] = SOURCE
    elif change == "with-verification":
        request["continuum_verification"] = {"result_id": "result", "artifact_id": "patch", "plan_sha256": "a" * 64}
    elif change == "threat-model":
        request["capability"] = "threat_model"
    expected = change in {"valid", "no-service", "code-review"}
    assert Draft202012Validator({**SCHEMA, "$ref": "#/$defs/RunInput"}).is_valid(request) is expected
    if expected:
        assert RunInput.model_validate(request).continuum_target is not None
    else:
        with pytest.raises(ValidationError):
            RunInput.model_validate(request)


@pytest.mark.parametrize("name", ["main", "release/current", "Head", "LATEST", "nUlL", "@", "bad..ref", ".hidden", "a/.hidden", "a.lock/next", "trailing.", "a b", "a@{b", "a\\b", "a//b", "a/"])
def test_branch_names_match_generated_contract(name):
    selector = {**SELECTOR, "record_revision": name}
    assert Draft202012Validator({**SCHEMA, "$ref": "#/$defs/ContinuumBranchSelector"}).is_valid(selector) is valid_branch(name)


def test_absent_selector_keeps_legacy_pin_and_each_capability_has_explicit_selection():
    settings = {"service_id": "security", "source_refs": [SOURCE], "capabilities": ["code_review", "vulnerability_remediation"]}
    assert branch_selection(settings, "tenant", "project") is None
    settings["continuum_branch_selector"] = SELECTOR
    assert branch_selection(settings, "tenant", "project") == {"selector": SELECTOR, "original_source_ref": SOURCE}
    assert branch_selection(settings, "tenant", "project", "code_review") is None
    settings["code_review_branch_selector"] = {**SELECTOR, "record_revision": "trunk"}
    assert branch_selection(settings, "tenant", "project", "code_review")["selector"]["record_revision"] == "trunk"


@pytest.mark.parametrize("change", [None, "foreign-repository", "wrong-capability", "null"])
def test_saved_selector_cannot_expand_source_selection(change):
    settings = {"service_id": "security", "source_refs": [SOURCE], "capabilities": ["vulnerability_remediation"],
                "continuum_branch_selector": deepcopy(SELECTOR)}
    if change == "foreign-repository":
        settings["continuum_branch_selector"]["record_id"] = "456"
    elif change == "wrong-capability":
        settings["capabilities"] = ["code_review"]
    elif change == "null":
        settings["continuum_branch_selector"] = None
    if change:
        with pytest.raises((ValueError, TypeError)):
            branch_selection(settings, "tenant", "project")
    else:
        assert branch_selection(settings, "tenant", "project") is not None
