"""Read an immutable native acceptance and publish its pinned measurement definition."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import criterion_producers
import measurement_plan
import native_source
import source_reader
import verify_campaign
from provider_profile_source import private_json


ROOT = Path(__file__).resolve().parents[4]
MAPPING = ROOT / criterion_producers.MAPPING_PATH


def _clock():
    return datetime.now(timezone.utc)


def observe(manifest, mapping, definition, config, read=None, request=None, clock=lambda: datetime.now(timezone.utc),
            *, contract=measurement_plan):
    read = native_source.gateway_read if read is None else read
    request = source_reader._github if request is None else request
    pins = verify_campaign._pilot_pins(manifest)
    selected, requirement = contract.selection(manifest)
    if contract.validate(definition) != selected["document_sha256"]:
        raise ValueError("measurement definition differs from accepted document digest")
    row = verify_campaign.required_pilot_criteria(mapping).get(contract.CRITERION_ID)
    if not isinstance(row, dict) or row.get("issue") != 8888 or row.get("scenario_kind") != "manual":
        raise ValueError("measurement definition differs from frozen S01 criterion")
    gateway = config.get("gateway") if isinstance(config, dict) else None
    if (not isinstance(gateway, dict) or not isinstance(gateway.get("url"), str) or
            gateway["url"] != "https://" + urlsplit(gateway["url"]).netloc or
            not isinstance(gateway.get("flow_id"), str) or
            not re.fullmatch(r"[a-f0-9-]{36}", gateway["flow_id"]) or
            hashlib.sha256(gateway["flow_id"].encode()).hexdigest() != selected["flow_id_sha256"] or
            not isinstance(gateway.get("authorization"), str) or not gateway["authorization"].startswith("Bearer ") or
            not isinstance(gateway.get("allowed_hosts"), list) or not gateway["allowed_hosts"] or
            not isinstance(gateway.get("decision_id"), str) or
            not re.fullmatch(r"[a-f0-9-]{36}", gateway["decision_id"])):
        raise ValueError("selected native measurement-plan authority is missing")
    url = gateway["url"] + "/api/orchestration/flows/" + quote(gateway["flow_id"], safe="") + "/plans"
    plans, plans_digest = read(url, gateway["authorization"], gateway["allowed_hosts"])
    if (not isinstance(plans, list) or not 1 <= len(plans) <= 200 or
            any(not isinstance(plan, dict) for plan in plans) or
            not isinstance(plans_digest, str) or not measurement_plan.DIGEST.fullmatch(plans_digest)):
        raise ValueError("native measurement-plan inventory is missing or invalid")
    current = [plan for plan in plans if plan.get("accepted_by_decision_id") and plan.get("superseded_at") is None]
    if (len(current) != 1 or current[0].get("plan_hash") != selected["accepted_plan_hash"] or
            current[0].get("version") != selected["accepted_plan_version"] or
            current[0].get("accepted_by_decision_id") != gateway["decision_id"]):
        raise ValueError("measurement-plan acceptance is missing, changed or superseded")
    accepted = current[0]
    plan_document = accepted.get("plan_document")
    pilot = manifest.get("pilot", manifest)
    pilot_pins = {**verify_campaign._pilot_pins(pilot), "dispatch_revision": pilot.get("dispatch_revision")}
    binding = {"campaign_id": manifest["campaign_id"], "source_revision": pilot_pins["source_revision"],
               "document_sha256": selected["document_sha256"], "requirement_revision": requirement}
    if (not isinstance(plan_document, dict) or plan_document.get("intent_ref") != "8887" or
            plan_document.get("devlake_" + contract.KEY) != binding or
            not isinstance(pilot_pins["dispatch_revision"], str) or
            not re.fullmatch(r"[a-f0-9]{40}", pilot_pins["dispatch_revision"]) or
            any(not re.fullmatch(r"[1-9][0-9]{0,18}", pilot_pins[key]) for key in ("run_id", "run_attempt"))):
        raise ValueError("measurement definition is not bound by the accepted campaign plan")
    requirements = [{"issue_number": 8888, "body_sha256": requirement}]
    criterion_producers.accepted_requirement_revisions(plan_document, requirements)
    path = f"repos/{source_reader.REPOSITORY}/actions/runs/{pilot_pins['run_id']}"
    workflow, workflow_digest = native_source.github_read(path, request)
    if (not isinstance(workflow, dict) or workflow.get("id") != int(pilot_pins["run_id"]) or
            workflow.get("run_attempt") != int(pilot_pins["run_attempt"]) or
            workflow.get("head_sha") != pilot_pins["dispatch_revision"] or
            workflow.get("event") != "workflow_dispatch" or
            str(workflow.get("path", "")).split("@", 1)[0] not in (
                ".github/workflows/devlake-poc-qualify.yml",
                source_reader.REPOSITORY + "/.github/workflows/devlake-poc-qualify.yml")):
        raise ValueError("measurement-plan pilot workflow differs from selected campaign")
    accepted_at = verify_campaign._instant(accepted.get("created_at"))
    started = verify_campaign._instant(workflow.get("created_at"))
    moment = clock()
    if not isinstance(moment, datetime) or moment.tzinfo is None or not accepted_at <= started <= moment:
        raise ValueError("measurement definitions were not accepted before the pilot")
    requirement_readback = criterion_producers.requirements_snapshot(requirements, started.isoformat(), request)
    inputs = contract.observe_inputs(definition, config) if hasattr(contract, "observe_inputs") else {}
    repeated, repeated_digest = read(url, gateway["authorization"], gateway["allowed_hosts"])
    repeated_workflow, repeated_workflow_digest = native_source.github_read(path, request)
    if (repeated != plans or repeated_digest != plans_digest or repeated_workflow != workflow or
            repeated_workflow_digest != workflow_digest):
        raise ValueError("measurement-plan native inputs changed during readback")
    receipt = {**pins, "criterion_id": contract.CRITERION_ID, "scenario_id": row["scenario_id"], "outcome": "pass",
               "observer": contract.OBSERVER, "evidence_ref": row["scenario_reference"],
               "observations": {contract.KEY: {
                   "scope": contract.SCOPE, **selected,
                   "campaign_id": manifest["campaign_id"], "requirement_revision": requirement,
                   "definition": definition, "pilot": pilot_pins, "plans_sha256": plans_digest,
                   "accepted_decision_sha256": hashlib.sha256(gateway["decision_id"].encode()).hexdigest(),
                   "requirements_sha256": requirement_readback["snapshot_sha256"],
                   "pilot_workflow_sha256": workflow_digest, "accepted_at": accepted_at.isoformat(),
                   "pilot_started_at": started.isoformat(), "observed_at": moment.isoformat(), **inputs}}}
    contract.validate_receipt(receipt, row, manifest)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read accepted S01 evaluation and measurement definitions")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--definition", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--criterion-id", choices=("S01-AC-01", "S01-AC-03"), default="S01-AC-03")
    args = parser.parse_args(argv)
    import evaluation_contract
    contract = evaluation_contract if args.criterion_id == "S01-AC-01" else measurement_plan
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_REPOSITORY") != source_reader.REPOSITORY:
        raise ValueError("protected measurement-plan source workflow context is required")
    manifest, definition, config = (private_json(path) for path in (args.manifest, args.definition, args.config))
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=15).strip()
    mapping_raw = MAPPING.read_bytes()
    pinned_mapping = subprocess.check_output(["git", "show", "HEAD:" + criterion_producers.MAPPING_PATH], cwd=ROOT, timeout=15)
    if (manifest.get("source_revision") != revision or os.environ.get("SOURCE_REVISION") != revision or
            mapping_raw != pinned_mapping or manifest.get("acceptance_mapping_sha256") != hashlib.sha256(mapping_raw).hexdigest()):
        raise ValueError("measurement-plan source or mapping differs from accepted checkout")
    for path in contract.CONTRACTS.values():
        pinned = subprocess.check_output(["git", "show", "HEAD:" + str(path.relative_to(ROOT))], cwd=ROOT, timeout=15)
        if path.read_bytes() != pinned:
            raise ValueError("measurement-plan contract differs from accepted checkout")
    receipt = observe(manifest, json.loads(mapping_raw), definition, config, clock=_clock, contract=contract)
    descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(receipt, output, sort_keys=True, allow_nan=False)


if __name__ == "__main__":
    main()
