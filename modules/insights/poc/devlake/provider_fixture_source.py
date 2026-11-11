"""Publish baseline native fixtures without claiming complete provider qualification."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import criterion_producers
import provider_evidence
import provider_profile_source
import source_reader
import verify_campaign


ROOT = Path(__file__).resolve().parents[4]
MAPPING = ROOT / criterion_producers.MAPPING_PATH
OBSERVER = "independent-baseline-provider-fixture-source"
MISSING = ["complete-native-field-comparison", "complete-capability-and-auth-path-qualification",
           "expanded-provider-fixtures"]
EXECUTION_OBSERVER = "independent-jenkins-execution-source"
TWO_PROVIDER_OBSERVER = "independent-two-provider-execution-source"
PROFILE_OBSERVER = "independent-seven-provider-profile-source"
SUPPLEMENT_OBSERVER = "independent-seven-provider-supplement-source"
EXECUTION_MISSING = ["unchanged-two-provider-reuse-oracle", "github-jira-extracted-execution", "complete-live-S10-acceptance"]


def validate_execution_receipt(receipt, row, manifest):
    pins = verify_campaign._pilot_pins(manifest)
    proof = receipt.get("observations") if isinstance(receipt, dict) else None
    measured = proof.get("discovery_execution") if isinstance(proof, dict) else None
    dual = isinstance(measured, dict) and measured.get("scope") == "two-provider-execution-measurement"
    if (not isinstance(receipt, dict) or set(receipt) != set(pins) |
            {"criterion_id", "scenario_id", "observer", "evidence_ref", "outcome", "observations"} or
            receipt.get("criterion_id") != "S10-AC-01" or
            row.get("criterion_id") != "S10-AC-01" or row.get("scenario_id") != "SCN-01" or
            row.get("issue") != 8902 or row.get("scenario_kind") != "automatic-e2e" or
            receipt.get("scenario_id") != row["scenario_id"] or receipt.get("evidence_ref") != row["scenario_reference"] or
            row["scenario_reference"] != "tests/e2e/product_onboarding/test_devlake_connectors.py::test_provider_reuse" or
            receipt.get("observer") != (TWO_PROVIDER_OBSERVER if dual else EXECUTION_OBSERVER) or
            receipt.get("outcome") != "not-run" or
            any(receipt.get(field) != value for field, value in pins.items()) or
            not isinstance(proof, dict) or set(proof) != {"discovery_execution", "missing_live_proof"} or
            proof["missing_live_proof"] != (["complete-live-S10-acceptance"] if dual else EXECUTION_MISSING) or
            not isinstance(measured, dict) or
            set(measured) != (set(pins) | ({"scope", "observations"} if dual else
                                     {"scope", "image", "provider_function", "execution_sha256", "operation_sha256", "native_sha256", "bindings_sha256"})) or
            any(measured.get(field) != value for field, value in pins.items()) or
            not dual and (measured.get("scope") != "partial-jenkins-execution-measurement" or
                          measured.get("provider_function") != "github.com/apache/devlake/plugins/jenkins/api.ADPListRemoteScopes")):
        raise ValueError("S10 execution prerequisite cannot replace the frozen two-provider acceptance")
    observations = measured["observations"] if dual else {"jenkins": measured}
    if dual and (not isinstance(observations, dict) or set(observations) != {"jenkins", "argocd"}):
        raise ValueError("S10 execution requires two distinct provider observations")
    for provider, observation in observations.items():
        if (not isinstance(observation, dict) or set(observation) != set(pins) |
                {"scope", "image", "provider_function", "execution_sha256", "operation_sha256",
                 "native_sha256", "bindings_sha256"} | ({"identity_sha256"} if dual else set()) or
                observation.get("scope") != f"partial-{provider}-execution-measurement" or
                observation.get("provider_function") !=
                f"github.com/apache/devlake/plugins/{provider}/api.ADPListRemoteScopes" or
                any(observation.get(field) != value for field, value in pins.items())):
            raise ValueError("S10 execution observation differs from its selected provider")
        image = observation["image"]
        if (not isinstance(image, dict) or set(image) != {"image_digest", "customization_commit", "source_manifest_sha256", "executable_sha256"} or
                image["customization_commit"] != pins["source_revision"] or
                image["image_digest"] != "sha256:" + pins["component_digests"]["connector"] or
                not isinstance(image["image_digest"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image["image_digest"]) or
                any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value) for value in
                    [image["source_manifest_sha256"], image["executable_sha256"], *[observation[key] for key in
                     ("execution_sha256", "operation_sha256", "native_sha256", "bindings_sha256")]])):
            raise ValueError("S10 execution prerequisite lacks source-bound OCI and native readback")
        if dual and (not isinstance(observation["identity_sha256"], dict) or
                     set(observation["identity_sha256"]) != {"operation_id", "binding_id", "connection_id"} or
                     any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                         for value in observation["identity_sha256"].values())):
            raise ValueError("S10 execution lacks independent connection readback")
    if dual and (observations["jenkins"]["image"] != observations["argocd"]["image"] or
                 any(observations["jenkins"]["identity_sha256"][field] ==
                     observations["argocd"]["identity_sha256"][field]
                     for field in ("operation_id", "binding_id", "connection_id"))):
        raise ValueError("S10 execution duplicates an operation, binding or connection")


def observe_execution(manifest, mapping, config, read=None, image_inspect=None):
    row = verify_campaign.required_pilot_criteria(mapping)["S10-AC-01"]
    measured = provider_profile_source.collect_execution(config, manifest, read, image_inspect)
    receipt = {**verify_campaign._pilot_pins(manifest), "criterion_id": "S10-AC-01", "scenario_id": "SCN-01",
               "observer": TWO_PROVIDER_OBSERVER if measured["scope"] == "two-provider-execution-measurement"
               else EXECUTION_OBSERVER, "evidence_ref": row["scenario_reference"], "outcome": "not-run",
               "observations": {"discovery_execution": measured, "missing_live_proof":
                                ["complete-live-S10-acceptance"] if measured["scope"] == "two-provider-execution-measurement"
                                else list(EXECUTION_MISSING)}}
    validate_execution_receipt(receipt, row, manifest)
    return receipt


def validate_profile_receipt(receipt, row, manifest):
    from provider_evidence import from_measurement

    pins = verify_campaign._pilot_pins(manifest)
    measured = receipt.get("observations", {}).get("provider_profile") if isinstance(receipt, dict) else None
    if (row.get("criterion_id") != "S14-AC-01" or row.get("issue") != 9449 or
            row.get("scenario_id") != "SCN-01" or
            row.get("scenario_reference") !=
            "modules/insights/tests/devlake_poc/test_s07.py::ProviderProfileSourceTests::test_seven_live_sources_and_profile_bindings_match_protected_selection" or
            not isinstance(receipt, dict) or set(receipt) != set(pins) |
            {"criterion_id", "scenario_id", "observer", "evidence_ref", "outcome", "observations"} or
            receipt.get("criterion_id") != "S14-AC-01" or receipt.get("scenario_id") != row["scenario_id"] or
            receipt.get("evidence_ref") != row["scenario_reference"] or
            receipt.get("observer") != PROFILE_OBSERVER or receipt.get("outcome") != "pass" or
            any(receipt.get(field) != value for field, value in pins.items()) or
            not isinstance(receipt.get("observations"), dict) or
            set(receipt["observations"]) != {"provider_profile"} or
            not isinstance(measured, dict) or set(measured) != set(pins) |
            {"scope", "observed_at", "observations", "provider_selection_digest"} or
            any(measured.get(field) != value for field, value in pins.items())):
        raise ValueError("S14 provider/Profile receipt differs from protected selection")
    verify_campaign._instant(measured.get("observed_at"))
    evidence = from_measurement(json.dumps(measured), manifest["criteria"]["S14-AC-01"]["ref"],
                                manifest.get("provider_selection"), pins["source_revision"],
                                pins["run_id"], pins["run_attempt"])
    if set(evidence) != provider_profile_source.PROVIDERS:
        raise ValueError("S14 provider/Profile measurement is incomplete")
    for provider in ("github", "jira"):
        observation = measured["observations"][provider]
        if (not isinstance(observation, dict) or set(observation) != {"response_sha256", "native_id_sha256"} or
                any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                    for value in observation.values())):
            raise ValueError("S14 native regression observation is incomplete")
    profile = measured["observations"]["profile"]
    if (not isinstance(profile, dict) or
            set(profile) != {"response_sha256", "bindings_sha256", "revision", "scope_sha256",
                             "selected_bindings_sha256"} or
            type(profile["revision"]) is not int or profile["revision"] < 1 or
            any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)
                for key, value in profile.items() if key != "revision")):
        raise ValueError("S14 Profile readback is incomplete")


def observe_profile(manifest, mapping, config, read=None):
    row = verify_campaign.required_pilot_criteria(mapping)["S14-AC-01"]
    selection = manifest.get("provider_selection")
    measured = provider_profile_source.collect_campaign(config, manifest, manifest["source_revision"],
                                                        read=read, selection=selection)
    receipt = {**verify_campaign._pilot_pins(manifest), "criterion_id": "S14-AC-01",
               "scenario_id": "SCN-01", "observer": PROFILE_OBSERVER,
               "evidence_ref": row["scenario_reference"], "outcome": "pass",
               "observations": {"provider_profile": measured}}
    validate_profile_receipt(receipt, row, manifest)
    return receipt


def observe_supplement(manifest, mapping, config, read=None):
    row = verify_campaign.required_pilot_criteria(mapping)["S14-AC-05"]
    selection = manifest.get("provider_selection")
    digest = provider_evidence.selection_digest(selection, manifest["source_revision"])
    measured = provider_profile_source.collect_campaign(
        config, manifest, manifest["source_revision"], read=read, selection=selection)
    if measured.get("provider_selection_digest") != digest:
        raise ValueError("S14 provider supplement differs from current selection")
    return {**verify_campaign._pilot_pins(manifest), "criterion_id": "S14-AC-05",
            "scenario_id": row["scenario_id"], "observer": SUPPLEMENT_OBSERVER,
            "evidence_ref": row["scenario_reference"], "outcome": "pass",
            "observations": {"provider_profile": measured}}


def validate_supplement_receipt(receipt, row, manifest, read_receipt):
    pins = verify_campaign._pilot_pins(manifest)
    measured = receipt.get("observations", {}).get("provider_profile") if isinstance(receipt, dict) else None
    criterion_ref = manifest.get("criteria", {}).get("S14-AC-05", {}).get("ref")
    provider_ref = manifest.get("provider_receipt", {}).get("ref")
    provider_digest = manifest.get("provider_receipt", {}).get("sha256")
    if (row.get("criterion_id") != "S14-AC-05" or row.get("issue") != 9449 or
            row.get("scenario_id") != "SCN-05" or
            not isinstance(receipt, dict) or set(receipt) != set(pins) |
            {"criterion_id", "scenario_id", "observer", "evidence_ref", "outcome", "observations"} or
            receipt.get("criterion_id") != row["criterion_id"] or
            receipt.get("scenario_id") != row["scenario_id"] or
            receipt.get("observer") != SUPPLEMENT_OBSERVER or
            receipt.get("evidence_ref") != row.get("scenario_reference") or
            receipt.get("outcome") != "pass" or
            any(receipt.get(field) != value for field, value in pins.items()) or
            not isinstance(receipt.get("observations"), dict) or
            set(receipt["observations"]) != {"provider_profile"} or
            not isinstance(measured, dict) or set(measured) != set(pins) |
            {"scope", "observed_at", "observations", "provider_selection_digest"} or
            any(measured.get(field) != value for field, value in pins.items()) or
            not isinstance(criterion_ref, str) or not criterion_ref.isdecimal() or
            not isinstance(provider_ref, str) or not provider_ref.isdecimal() or
            criterion_ref == provider_ref or not isinstance(provider_digest, str)):
        raise ValueError("S14 supplement differs from protected provider proof")
    verify_campaign._instant(measured["observed_at"])
    primary = read_receipt(provider_ref)
    if not isinstance(primary, bytes) or hashlib.sha256(primary).hexdigest() != provider_digest:
        raise ValueError("S14 independent provider proof digest differs")
    primary_measurement = json.loads(primary)
    if (not isinstance(primary_measurement, dict) or
            any(primary_measurement.get(field) != value for field, value in pins.items()) or
            not isinstance(primary_measurement.get("observed_at"), str)):
        raise ValueError("S14 independent provider proof differs from selected campaign")
    verify_campaign._instant(primary_measurement["observed_at"])
    selection = manifest.get("provider_selection")
    source_revision = pins["source_revision"]
    provider_evidence.from_measurement(
        json.dumps(measured), criterion_ref, selection, source_revision, pins["run_id"], pins["run_attempt"])
    provider_evidence.from_measurement(
        primary, provider_ref, selection, source_revision, pins["run_id"], pins["run_attempt"])
    if measured["observations"] != primary_measurement["observations"]:
        raise ValueError("S14 supplement differs from independent current provider readback")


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
    parser.add_argument("--criterion-id", choices=("S01-AC-02", "S10-AC-01", "S14-AC-01", "S14-AC-05"), default="S01-AC-02")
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
    if args.criterion_id in ("S14-AC-01", "S14-AC-05"):
        protected_selection = json.loads(os.environ.get("ADP_DEVLAKE_PROVIDER_SELECTION", "null"))
        if manifest.get("provider_selection") is None or manifest["provider_selection"] != protected_selection:
            raise ValueError("S14 protected provider selection differs from selected campaign")
    producer = {"S01-AC-02": observe, "S10-AC-01": observe_execution,
                "S14-AC-01": observe_profile, "S14-AC-05": observe_supplement}[args.criterion_id]
    receipt = producer(manifest, json.loads(mapping_raw), config)
    descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(receipt, output, sort_keys=True, allow_nan=False)


if __name__ == "__main__":
    main()
