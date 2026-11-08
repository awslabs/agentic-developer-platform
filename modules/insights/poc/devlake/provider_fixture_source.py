"""Publish baseline native fixtures without claiming complete provider qualification."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import criterion_producers
import provider_profile_source
import source_reader
import verify_campaign


ROOT = Path(__file__).resolve().parents[4]
MAPPING = ROOT / criterion_producers.MAPPING_PATH
OBSERVER = "independent-baseline-provider-fixture-source"
MISSING = ["complete-native-field-comparison", "complete-capability-and-auth-path-qualification",
           "expanded-provider-fixtures"]
EXECUTION_OBSERVER = "independent-jenkins-execution-source"
EXECUTION_MISSING = ["unchanged-two-provider-reuse-oracle", "github-jira-extracted-execution", "complete-live-S10-acceptance"]


def validate_execution_receipt(receipt, row, manifest):
    pins = verify_campaign._pilot_pins(manifest)
    proof = receipt.get("observations") if isinstance(receipt, dict) else None
    measured = proof.get("discovery_execution") if isinstance(proof, dict) else None
    if (not isinstance(receipt, dict) or receipt.get("criterion_id") != "S10-AC-01" or
            row.get("criterion_id") != "S10-AC-01" or row.get("scenario_id") != "SCN-01" or
            row.get("issue") != 8902 or row.get("scenario_kind") != "automatic-e2e" or
            receipt.get("scenario_id") != row["scenario_id"] or receipt.get("evidence_ref") != row["scenario_reference"] or
            row["scenario_reference"] != "tests/e2e/product_onboarding/test_devlake_connectors.py::test_provider_reuse" or
            receipt.get("observer") != EXECUTION_OBSERVER or receipt.get("outcome") != "not-run" or
            any(receipt.get(field) != value for field, value in pins.items()) or
            not isinstance(proof, dict) or set(proof) != {"discovery_execution", "missing_live_proof"} or
            proof["missing_live_proof"] != EXECUTION_MISSING or not isinstance(measured, dict) or
            set(measured) != set(pins) | {"scope", "image", "provider_function", "execution_sha256", "operation_sha256", "native_sha256", "bindings_sha256"} or
            measured.get("scope") != "partial-jenkins-execution-measurement" or
            any(measured.get(field) != value for field, value in pins.items()) or
            measured.get("provider_function") != "github.com/apache/devlake/plugins/jenkins/api.ADPListRemoteScopes"):
        raise ValueError("S10 execution prerequisite cannot replace the frozen two-provider acceptance")
    image = measured["image"]
    if (not isinstance(image, dict) or set(image) != {"image_digest", "customization_commit", "source_manifest_sha256", "executable_sha256"} or
            image["customization_commit"] != pins["source_revision"] or
            image["image_digest"] != "sha256:" + pins["component_digests"]["connector"] or
            not isinstance(image["image_digest"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image["image_digest"]) or
            any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value) for value in
                [image["source_manifest_sha256"], image["executable_sha256"], *[measured[key] for key in
                 ("execution_sha256", "operation_sha256", "native_sha256", "bindings_sha256")]])):
        raise ValueError("S10 execution prerequisite lacks source-bound OCI and native readback")


def observe_execution(manifest, mapping, config, read=None, image_inspect=None):
    row = verify_campaign.required_pilot_criteria(mapping)["S10-AC-01"]
    measured = provider_profile_source.collect_execution(config, manifest, read, image_inspect)
    receipt = {**verify_campaign._pilot_pins(manifest), "criterion_id": "S10-AC-01", "scenario_id": "SCN-01",
               "observer": EXECUTION_OBSERVER, "evidence_ref": row["scenario_reference"], "outcome": "not-run",
               "observations": {"discovery_execution": measured, "missing_live_proof": list(EXECUTION_MISSING)}}
    validate_execution_receipt(receipt, row, manifest)
    return receipt


def validate_receipt(receipt, row, manifest):
    pins = verify_campaign._pilot_pins(manifest)
    proof = receipt.get("observations") if isinstance(receipt, dict) else None
    measurement = proof.get("provider_profile") if isinstance(proof, dict) else None
    observed = measurement.get("observations") if isinstance(measurement, dict) else None
    if (not isinstance(receipt, dict) or receipt.get("criterion_id") != "S01-AC-02" or
            row.get("criterion_id") != "S01-AC-02" or row.get("scenario_id") != "SCN-02" or
            row.get("issue") != 8888 or row.get("scenario_kind") != "manual" or
            receipt.get("scenario_id") != row["scenario_id"] or
            receipt.get("evidence_ref") != row.get("scenario_reference") or
            receipt.get("observer") != OBSERVER or receipt.get("outcome") != "not-run" or
            any(receipt.get(field) != value for field, value in pins.items()) or
            not isinstance(proof, dict) or set(proof) != {"provider_profile", "missing_live_proof"} or
            proof["missing_live_proof"] != MISSING or
            not isinstance(measurement, dict) or
            set(measurement) != set(pins) | {"scope", "observed_at", "observations"} or
            measurement["scope"] != "live-source-measurement" or
            any(measurement.get(field) != value for field, value in pins.items()) or
            not isinstance(observed, dict) or set(observed) != {"github", "jira", "profile"}):
        raise ValueError("baseline provider fixture receipt differs from pinned partial coverage")
    verify_campaign._instant(measurement["observed_at"])
    for provider, fields in (
        ("github", {"response_sha256", "native_id_sha256"}),
        ("jira", {"response_sha256", "native_id_sha256"}),
        ("profile", {"response_sha256", "bindings_sha256", "revision", "scope_sha256", "selected_bindings_sha256"}),
    ):
        snapshot = observed[provider]
        if (not isinstance(snapshot, dict) or set(snapshot) != fields or
                any(not isinstance(snapshot[field], str) or not re.fullmatch(r"[a-f0-9]{64}", snapshot[field])
                    for field in fields - {"revision"}) or
                provider == "profile" and (type(snapshot["revision"]) is not int or snapshot["revision"] < 1)):
            raise ValueError("baseline provider fixture receipt lacks independent native snapshots")


def observe(manifest, mapping, config, read=None):
    row = verify_campaign.required_pilot_criteria(mapping)["S01-AC-02"]
    measurement = provider_profile_source.collect_campaign(
        config, manifest, manifest["source_revision"], read=read)
    receipt = {**verify_campaign._pilot_pins(manifest), "criterion_id": "S01-AC-02", "scenario_id": "SCN-02",
               "observer": OBSERVER, "evidence_ref": row["scenario_reference"], "outcome": "not-run",
               "observations": {"provider_profile": measurement, "missing_live_proof": list(MISSING)}}
    validate_receipt(receipt, row, manifest)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read baseline native provider fixtures; full S01 proof remains not-run")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--criterion-id", choices=("S01-AC-02", "S10-AC-01"), default="S01-AC-02")
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_REPOSITORY") != source_reader.REPOSITORY:
        raise ValueError("protected provider fixture source workflow context is required")
    manifest, config = (provider_profile_source.private_json(path) for path in (args.manifest, args.config))
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=15).strip()
    mapping_raw = MAPPING.read_bytes()
    pinned = subprocess.check_output(["git", "show", "HEAD:" + criterion_producers.MAPPING_PATH], cwd=ROOT, timeout=15)
    if (not re.fullmatch(r"[a-f0-9]{40}", revision) or manifest.get("source_revision") != revision or
            os.environ.get("SOURCE_REVISION") != revision or mapping_raw != pinned or
            manifest.get("acceptance_mapping_sha256") != hashlib.sha256(mapping_raw).hexdigest()):
        raise ValueError("provider fixture source or mapping differs from accepted checkout")
    producer = observe_execution if args.criterion_id == "S10-AC-01" else observe
    receipt = producer(manifest, json.loads(mapping_raw), config)
    descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(receipt, output, sort_keys=True, allow_nan=False)


if __name__ == "__main__":
    main()
