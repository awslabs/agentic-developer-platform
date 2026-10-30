"""Run authorized Product bootstrap or native readback through the shared release."""

import argparse
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

import httpx

import qualification_well_architected as driver
import qualification_well_architected_bootstrap as bootstrap
from release_context import release_identity


WORKFLOW = ".github/workflows/l5-services-release.yml"
SCOPE = "selected_product_native_readback"
LIMITATIONS = ["provider_source_coverage_unverified", "full_live_acceptance_not_evaluated"]


def arguments(argv, *, emitter=False):
    parser = argparse.ArgumentParser(description=__doc__)
    if not emitter:
        parser.add_argument("action", choices=("preflight", "run"))
    parser.add_argument("source_sha")
    parser.add_argument("fixture_path")
    parser.add_argument("evidence_dir")
    return parser.parse_args(argv)


def selected_release(options):
    selected, fixture = driver.load_selection(options.fixture_path, options.fixture_path, options.source_sha)
    identity = release_identity(os.environ)
    if identity["service"] != "well_architected" or identity["source_revision"] != options.source_sha:
        raise ValueError("qualification differs from selected workflow")
    fixture_digest = sha256(Path(options.fixture_path).read_bytes()).hexdigest()
    if os.environ.get("L5_FIXTURE_DIGEST") != fixture_digest:
        raise ValueError("qualification fixture differs from materialized selection")
    directory = Path(options.evidence_dir)
    driver.private_output(directory / "qualification.json")
    context = {key: identity[key] for key in (
        "service", "environment", "repository_id", "run_id", "run_attempt",
        "source_revision", "definition_revision", "correlation", "contract_digest")}
    context.update(workflow_path=WORKFLOW, fixture_sha256=fixture_digest)
    return selected, fixture, directory, context


def main(argv=None):
    options = arguments(argv)
    try:
        selected, fixture, directory, context = selected_release(options)
        destination = driver.private_output(directory / "native-observations.json")
        driver.private_output(directory / "delivery-evidence.json")
        if any("bootstrap" in case for case in selected["cases"]):
            if options.action == "preflight":
                bootstrap.preflight(selected["cases"], driver.product_connection)
                print("Well-Architected Product prerequisites checked; setup and generation wait for resumed consumers")
                return 0
            resolved = bootstrap.run(selected["cases"], driver.product_connection)
            selection = {**selected, "cases": resolved}
        else:
            resolved = None
            selection = selected
        cases = driver.observe_selection(selection, fixture)
        if options.action == "run":
            driver.write_private(destination, {
                "schema_version": 1, "context": context, "observed_at": datetime.now(UTC).isoformat(),
                "qualification_scope": SCOPE, "provider_coverage": "provider_coverage_unverified",
                "limitations": LIMITATIONS, "cases": cases,
                "resolved_selection": resolved,
            })
        print("Well-Architected qualification " + options.action + " completed; live acceptance remains separate")
        return 0
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
        print("Well-Architected release qualification unavailable or incompatible", file=sys.stderr)
        return 1


def emit(argv=None):
    options = arguments(argv, emitter=True)
    try:
        selected, fixture, directory, context = selected_release(options)
        qualification_path = driver.private_output(directory / "qualification.json")
        delivery_path = driver.private_output(directory / "delivery-evidence.json")
        observation_path = directory / "native-observations.json"
        observation = driver.private_json(observation_path)
        now = datetime.now(UTC)
        observed_at = datetime.fromisoformat(observation["observed_at"].replace("Z", "+00:00"))
        if (observation.get("schema_version") != 1 or observation.get("context") != context
                or observation.get("qualification_scope") != SCOPE
                or observation.get("provider_coverage") != "provider_coverage_unverified"
                or observation.get("limitations") != LIMITATIONS or observed_at.tzinfo is None
                or not now - timedelta(minutes=15) <= observed_at <= now + timedelta(minutes=1)):
            raise ValueError("native observations are stale or belong to another release")
        if any("bootstrap" in case for case in selected["cases"]):
            resolved = bootstrap.validate_resolved(selected["cases"], observation.get("resolved_selection"))
            selected = {**selected, "cases": resolved}
        current_cases = driver.observe_selection(selected, fixture)
        if observation.get("cases") != json.loads(json.dumps(current_cases, default=str)):
            raise ValueError("native observations differ from current Product and provider readbacks")
        report = {
            "schema_version": 1, **context, "qualification_scope": SCOPE,
            "observed_at": datetime.now(UTC).isoformat(), "outcome": "passed",
            "limitations": LIMITATIONS, "live_acceptance": "not_evaluated",
            "native_observation_sha256": sha256(observation_path.read_bytes()).hexdigest(),
            "cases": current_cases,
        }
        driver.write_private(qualification_path, report)
        driver.write_private(delivery_path, {
            "schema_version": 2, "component": "l5-well-architected", **context,
            "qualification_scope": SCOPE, "qualification_artifact": qualification_path.name,
            "qualification_sha256": sha256(qualification_path.read_bytes()).hexdigest(),
            "required_checks": [{"name": SCOPE, "outcome": "passed", "evidence_verified": True}],
            "limitations": LIMITATIONS, "live_acceptance": "not_evaluated",
        })
        print("Well-Architected source-bound readbacks emitted privately; live acceptance remains separate")
        return 0
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError):
        print("Well-Architected qualification evidence unavailable or incompatible", file=sys.stderr)
        return 1
