"""Validate accepted measurement definitions, not measured campaign outcomes."""

import hashlib
import json
import math
import re
from pathlib import Path


DIGEST = re.compile(r"[a-f0-9]{64}\Z")
KEY = "measurement_plan"
CRITERION_ID = "S01-AC-03"
OBSERVER = "independent-measurement-plan-source"
SCOPE = "native-accepted-measurement-definition"
ROOT = Path(__file__).resolve().parents[4]
CONTRACTS = {
    "measurement_plan": ROOT / "docs/engineering-insights/devlake-poc/measurement-plan.md",
    "pilot_bounds": ROOT / "docs/engineering-insights/devlake-poc/pilot-contract.json",
}
METRICS = {
    "freshness_p95_minutes": {
        "formula": "nearest-rank-p95((first-authorized-read-at-source-at)/60)",
        "denominator": "all-frozen-updates",
    },
    "query_seconds": {"formula": "nearest-rank-p95(query-seconds)", "denominator": "all-observed-queries"},
    "worker_vcpu_per_job": {"formula": "whole-attempt-peak", "denominator": "all-owned-job-attempts"},
    "worker_memory_mib_per_job": {"formula": "whole-attempt-peak", "denominator": "all-owned-job-attempts"},
    "incremental_storage_gib_per_cell": {"formula": "physical-size-minus-baseline", "denominator": "all-selected-cells"},
    "cost_usd": {"formula": "compare-estimate-and-attributable-bill", "denominator": "full-campaign"},
}
RECONCILIATION = {
    "identity": ["update_id", "revision"], "duplicates": "reject", "foreign_updates": "reject",
    "unauthorized_reads": "unavailable", "negative_lags": "unavailable",
}
LIMITS = {"controlled_updates", "minimum_observation_hours", "freshness_p95_minutes",
          "worker_vcpu_per_job", "worker_memory_mib_per_job", "incremental_storage_gib_per_cell",
          "total_incremental_budget_usd"}


def digest(document):
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def validate(document):
    contracts = {name: path.read_bytes() for name, path in CONTRACTS.items()}
    if (not isinstance(document, dict) or set(document) != {
            "schema_version", "version", "contracts", "limits", "metrics", "reconciliation", "missing_input"} or
            document["schema_version"] != "devlake-measurement-plan/1" or
            type(document["version"]) is not int or document["version"] < 1 or
            document["contracts"] != {name: hashlib.sha256(raw).hexdigest() for name, raw in contracts.items()} or
            document["metrics"] != METRICS or document["reconciliation"] != RECONCILIATION or
            document["missing_input"] != "unavailable"):
        raise ValueError("measurement definitions omit or change a required contract, formula, population or reconciliation rule")
    limits = document["limits"]
    bounds = json.loads(contracts["pilot_bounds"])["limits"]
    if (not isinstance(limits, dict) or set(limits) != LIMITS or
            any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in limits.values()) or
            limits["controlled_updates"] != bounds["controlled_updates"] or
            limits["minimum_observation_hours"] < bounds["minimum_observation_hours"] or
            any(limits[key] > bounds[key] for key in LIMITS - {"controlled_updates", "minimum_observation_hours"}) or
            limits["worker_vcpu_per_job"] <= 0 or limits["worker_memory_mib_per_job"] <= 0):
        raise ValueError("measurement limits omit or weaken the frozen sample and bounds")
    return digest(document)


def selection(manifest, key=KEY):
    selected = manifest.get(key) if isinstance(manifest, dict) else None
    if (not isinstance(selected, dict) or set(selected) != {
            "document_sha256", "accepted_plan_hash", "accepted_plan_version", "flow_id_sha256"} or
            any(not isinstance(selected[key], str) or not DIGEST.fullmatch(selected[key])
                for key in ("document_sha256", "accepted_plan_hash", "flow_id_sha256")) or
            type(selected["accepted_plan_version"]) is not int or selected["accepted_plan_version"] < 1 or
            not isinstance(manifest.get("campaign_id"), str) or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", manifest["campaign_id"])):
        raise ValueError("accepted measurement-plan selection is missing or invalid")
    requirements = manifest.get("requirements")
    if not isinstance(requirements, list):
        raise ValueError("measurement-plan requirement revision is missing")
    matches = [entry for entry in requirements if isinstance(entry, dict) and entry.get("issue_number") == 8888]
    if (len(matches) != 1 or not isinstance(matches[0].get("body_sha256"), str) or
            not DIGEST.fullmatch(matches[0]["body_sha256"])):
        raise ValueError("measurement-plan requirement revision is missing or ambiguous")
    return selected, matches[0]["body_sha256"]


def validate_receipt(observation, row, manifest):
    return validate_definition_receipt(observation, row, manifest, validate, KEY, OBSERVER, SCOPE)


def validate_definition_receipt(observation, row, manifest, validator, key, observer, scope):
    from verify_campaign import _instant, _pilot_pins

    selected, requirement = selection(manifest, key)
    measurements = observation.get("observations")
    proof = measurements.get(key) if isinstance(measurements, dict) else None
    pilot = manifest.get("pilot", manifest)
    pilot_pins = {**_pilot_pins(pilot), "dispatch_revision": pilot.get("dispatch_revision")}
    if (observation.get("observer") != observer or
            observation.get("evidence_ref") != row.get("scenario_reference") or
            observation.get("outcome") != "pass" or not isinstance(proof, dict) or
            proof.get("scope") != scope or
            any(proof.get(key) != value for key, value in selected.items()) or
            proof.get("campaign_id") != manifest["campaign_id"] or proof.get("pilot") != pilot_pins or
            proof.get("requirement_revision") != requirement or
            not isinstance(proof.get("definition"), dict) or validator(proof["definition"]) != selected["document_sha256"] or
            any(not isinstance(proof.get(key), str) or not DIGEST.fullmatch(proof[key]) for key in
                ("plans_sha256", "accepted_decision_sha256", "requirements_sha256", "pilot_workflow_sha256"))):
        raise ValueError("measurement-plan receipt differs from native acceptance or selected definition")
    if not (_instant(proof.get("accepted_at")) <= _instant(proof.get("pilot_started_at")) <=
            _instant(proof.get("observed_at"))):
        raise ValueError("measurement definitions were not accepted before the pilot")
