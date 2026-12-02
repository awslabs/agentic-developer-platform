"""Validate a recorded evaluation contract without approving live readiness."""

import hashlib
import json

import measurement_plan
from provider_profile_source import private_json


KEY = "evaluation_contract"
CRITERION_ID = "S01-AC-01"
OBSERVER = "independent-evaluation-contract-source"
SCOPE = "native-accepted-evaluation-contract"
DIGEST = measurement_plan.DIGEST
CONTRACTS = {
    name: measurement_plan.ROOT / "docs/engineering-insights/devlake-poc" / filename
    for name, filename in (
        ("evaluation_contract", "evaluation-contract.md"), ("architecture", "architecture.md"),
        ("optional_deployment", "optional-deployment.md"), ("readiness", "readiness.md"),
        ("pilot_bounds", "pilot-contract.json"), ("field_map", "source-field-map.json"),
    )
}


def validate(document):
    contracts = {name: path.read_bytes() for name, path in CONTRACTS.items()}
    if (not isinstance(document, dict) or set(document) - {"billing_attribution", "cost_calculation"} != {"schema_version", "version", "contracts", "readiness"} or
            document["schema_version"] != "devlake-evaluation-contract/1" or
            type(document["version"]) is not int or document["version"] < 1 or
            document["contracts"] != {name: hashlib.sha256(raw).hexdigest() for name, raw in contracts.items()}):
        raise ValueError("evaluation definition omits or changes a required contract")
    fields = json.loads(contracts["pilot_bounds"])["private_binding_fields"]
    readiness = document["readiness"]
    if (not isinstance(readiness, dict) or set(readiness) != set(fields) or
            any(not isinstance(row, dict) or set(row) != {"state", "record_sha256"} or
                row["state"] not in ("recorded", "unverified", "blocked") or
                not isinstance(row["record_sha256"], str) or not DIGEST.fullmatch(row["record_sha256"])
                for row in readiness.values())):
        raise ValueError("evaluation readiness must record every private binding and preserve unknowns")
    if "billing_attribution" in document:
        import attributed_billing_source
        attributed_billing_source.validate_policy(document["billing_attribution"])
    if "cost_calculation" in document:
        import cost_calculation
        cost_calculation.validate(document["cost_calculation"])
    return measurement_plan.digest(document)


def selection(manifest):
    return measurement_plan.selection(manifest, KEY)


def observe_inputs(document, config):
    paths = config.get("readiness_records")
    if not isinstance(paths, dict) or set(paths) != set(document["readiness"]):
        raise ValueError("private readiness records are missing")
    for field, selected in document["readiness"].items():
        record = private_json(paths[field])
        if (set(record) != {"field", "state", "details"} or record["field"] != field or
                record["state"] != selected["state"] or not isinstance(record["details"], dict) or
                not record["details"] or measurement_plan.digest(record) != selected["record_sha256"]):
            raise ValueError("private readiness record differs from the accepted evaluation contract")
    return {"readiness_snapshot_sha256": measurement_plan.digest(document["readiness"])}


def validate_receipt(observation, row, manifest):
    measurement_plan.validate_definition_receipt(observation, row, manifest, validate, KEY, OBSERVER, SCOPE)
    proof = observation["observations"][KEY]
    if proof.get("readiness_snapshot_sha256") != measurement_plan.digest(proof["definition"]["readiness"]):
        raise ValueError("evaluation receipt lacks the accepted private readiness snapshot")
