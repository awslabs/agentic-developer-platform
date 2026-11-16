"""Two-pass catalog acceptance for #8273, without broader onboarding claims."""

import argparse
import os
from pathlib import Path
import subprocess

from tests.e2e.product_onboarding.product_completion_attempt import _execute_verified_passes, load
from tests.e2e.product_onboarding.product_completion_regression import _identity, select_manifest
from tests.e2e.product_onboarding.product_completion_release import SHA
from tests.e2e.product_onboarding.product_completion_runner import catalog_selection, required_cases, run_catalog_suite
from tests.e2e.product_onboarding.product_v02_record import private_json

WORKFLOW = "product-catalog-regression-standalone"
SCOPE = "product-catalog-8273"
CASE_IDS = tuple(f"issue-8273-ac-{number:02}" for number in (1, 2, 3))
CHECK_IDS = (*CASE_IDS, "baseline-regression", "repeatability", "cleanup", "evidence-index")


def guard(environment):
    _identity(environment, WORKFLOW)
    source = environment.get("GITHUB_SHA", "")
    if (environment.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or not SHA.fullmatch(source) or source != environment.get("GITHUB_WORKFLOW_SHA")
            or source != environment.get("EXPECTED_SOURCE_REVISION")):
        raise ValueError("Catalog acceptance requires its immutable reviewed main workflow")
    if any(environment.get(key) for key in (
            "ADP_CORRELATION", "ADP_SOURCE_REVISION", "ADP_DEFINITION_REVISION", "ADP_CONTRACT_DIGEST")):
        raise ValueError("Catalog acceptance cannot claim engine transport")


def preflight(environment, *, output=subprocess.check_output, run=subprocess.run):
    guard(environment)
    source = environment["GITHUB_SHA"]
    if (output(["git", "rev-parse", "HEAD"], text=True).strip() != source
            or run(["git", "merge-base", "--is-ancestor", source, "refs/remotes/origin/main"],
                   check=False, capture_output=True, timeout=30).returncode):
        raise ValueError("Catalog acceptance checkout differs from reviewed main")


def cases():
    # Keep the original catalog inventory authoritative, including all four
    # actual API/browser selectors and their fixture ownership contracts.
    all_cases = required_cases()
    selected = {key: all_cases[key] for key in CASE_IDS}
    catalog_selection(selected)
    return selected


def select(root, environment):
    guard(environment)
    manifest = select_manifest(
        Path(root) / "release-manifest.json", release_id=environment["PRODUCT_RELEASE_ID"],
        manifest_sha256=environment["PRODUCT_RELEASE_MANIFEST_SHA256"], environment=environment,
    )
    return private_json(Path(root) / "required-checks.json", {
        "release_id": manifest["release_id"], "manifest_sha256": environment["PRODUCT_RELEASE_MANIFEST_SHA256"],
        "mode": "standalone", "scope": SCOPE, "required_checks": CHECK_IDS,
    })


def publish(root, environment):
    guard(environment)
    root = Path(root)
    selection = load(root, root / "required-checks.json")
    if (selection.get("mode") != "standalone" or selection.get("scope") != SCOPE
            or selection.get("required_checks") != list(CHECK_IDS)):
        raise ValueError("Catalog acceptance requires its exact scoped check selection")
    selected = cases()

    def inventory(directory, *, namespace_prefix):
        return run_catalog_suite(selected, evidence_root=directory, execute=None, namespace_prefix=namespace_prefix)

    checks = _execute_verified_passes(root, environment, cases=selected, inventory_runner=inventory, scope=SCOPE)
    if {item["id"] for item in checks} != set(CHECK_IDS):
        raise ValueError("Catalog acceptance has missing or unexpected checks")
    return private_json(Path(root) / "catalog-results.json", {
        "mode": "standalone", "scope": SCOPE, "issue_numbers": [8273],
        "run_id": int(environment["GITHUB_RUN_ID"]), "run_attempt": int(environment["GITHUB_RUN_ATTEMPT"]),
        "source_revision": environment["PRODUCT_EXPECTED_REVISION"],
        "workflow_revision": environment["GITHUB_WORKFLOW_SHA"],
        "checks": checks, "cleanup": "passed", "broader_product_profile_complete": False,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "select", "publish"))
    parser.add_argument("--directory", type=Path)
    args = parser.parse_args()
    if args.action == "preflight":
        preflight(os.environ)
    elif args.directory is None:
        parser.error("select and publish require --directory")
    else:
        print((select if args.action == "select" else publish)(args.directory, os.environ))


if __name__ == "__main__":
    main()
