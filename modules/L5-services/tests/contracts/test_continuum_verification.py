"""The wire selector identifies a retained plan; it cannot grant source access."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from l5_services.run_input import RunInput
from pydantic import ValidationError

SOURCE = dict(
    tenant_id="tenant", project_id="project", source_connection_id="git", record_type="repository_commit", record_id="repo", record_revision="b" * 40
)
SELECTOR = dict(result_id="result", artifact_id="patch", plan_sha256="a" * 64)
REQUEST = dict(
    service_id="security",
    configuration_revision=1,
    binding_id="binding",
    capability="vulnerability_remediation",
    sources=[SOURCE],
    continuum_verification=SELECTOR,
)
SCHEMA = json.loads((Path(__file__).resolve().parents[4] / "docs/l5-services/contracts/v1/schemas.json").read_text())


@pytest.mark.parametrize(
    "change",
    [
        "valid",
        "no-service",
        "attempt",
        "null-attempt",
        "null-selector",
        "extra-source",
        "caller-source",
        "bad-hash",
        "bad-attempt",
        "empty-result",
        "long-result",
        "code-review",
        "well-architected",
    ],
)
def test_runtime_and_contract_accept_same_bounded_selector(change):
    request = deepcopy(REQUEST)
    selector = request["continuum_verification"]
    if change == "no-service":
        request.pop("service_id")
    elif change == "attempt":
        selector["attempt_id"] = "00000000-0000-4000-8000-000000000001"
    elif change == "null-attempt":
        selector["attempt_id"] = None
    elif change == "null-selector":
        request["continuum_verification"] = None
    elif change == "extra-source":
        request["sources"].append(deepcopy(SOURCE))
    elif change == "caller-source":
        selector["source_ref"] = deepcopy(SOURCE)
    elif change == "bad-hash":
        selector["plan_sha256"] = "A" * 64
    elif change == "bad-attempt":
        selector["attempt_id"] = "00000000-0000-1000-8000-000000000001"
    elif change == "empty-result":
        selector["result_id"] = ""
    elif change == "long-result":
        selector["result_id"] = "r" * 37
    elif change == "code-review":
        request["capability"] = "code_review"
    elif change == "well-architected":
        request.update(service_id="well_architected", capability="architecture_review")
    expected = change in {"valid", "no-service", "attempt", "null-attempt"}
    assert Draft202012Validator({**SCHEMA, "$ref": "#/$defs/RunInput"}).is_valid(request) is expected
    if expected:
        assert RunInput.model_validate(request).continuum_verification is not None
    else:
        with pytest.raises(ValidationError):
            RunInput.model_validate(request)
