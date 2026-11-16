"""Publish current, independently observed Product components without engine claims."""

import argparse
import os
from pathlib import Path
import subprocess

from tests.e2e.product_onboarding.product_completion_release import (
    SHA, _private, _write, observed_actions, observed_manifest,
)

WORKFLOW = ".github/workflows/product-profile-release-standalone.yml"


def identity(environment):
    source = environment.get("GITHUB_SHA", "")
    if (environment.get("GITHUB_REPOSITORY") != "aws-e/adp"
            or environment.get("GITHUB_REF") != "refs/heads/main"
            or environment.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or environment.get("GITHUB_WORKFLOW_REF") != "aws-e/adp/" + WORKFLOW + "@refs/heads/main"
            or not SHA.fullmatch(source)
            or source != environment.get("GITHUB_WORKFLOW_SHA")
            or source != environment.get("EXPECTED_SOURCE_REVISION")
            or environment.get("ENVIRONMENT") != "dev"
            or any(environment.get(key) for key in (
                "ADP_CORRELATION", "ADP_CONTRACT_DIGEST", "ADP_DEFINITION_REVISION", "ADP_SOURCE_REVISION"))):
        raise ValueError("Standalone release requires its reviewed immutable source and no engine transport")
    values = {}
    for key in ("GITHUB_REPOSITORY_ID", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        value = environment.get(key, "")
        if not value.isdecimal() or int(value) <= 0:
            raise ValueError("Standalone release run identity is incomplete")
        values[key] = int(value)
    return {
        "repository": environment["GITHUB_REPOSITORY"], "repository_id": values["GITHUB_REPOSITORY_ID"],
        "source_revision": source, "workflow_revision": source, "workflow_path": WORKFLOW,
        "run_id": values["GITHUB_RUN_ID"], "run_attempt": values["GITHUB_RUN_ATTEMPT"],
        "release_id": f"product-{values['GITHUB_RUN_ID']}-{values['GITHUB_RUN_ATTEMPT']}",
        "environment": "dev", "suite": "product-profile", "max_parallel": 8, "origin": "standalone",
    }


def preflight(environment, *, run=subprocess.run, output=subprocess.check_output):
    selected = identity(environment)
    actual = output(["git", "rev-parse", "HEAD"], text=True).strip()
    if actual != selected["source_revision"] or run(
        ["git", "merge-base", "--is-ancestor", actual, "refs/remotes/origin/main"],
        check=False, capture_output=True, timeout=30,
    ).returncode:
        raise ValueError("Standalone release checkout is not its reviewed main source")
    return selected


def publish(root, environment, *, observer):
    selected = preflight(environment)
    root = Path(root)
    # The observer reads signed component receipts, verifies serving runtime and
    # schema, and installs the served CLI. It never deploys or creates fixtures.
    observer(root, {**environment, "ADP_SOURCE_REVISION": selected["source_revision"]})
    desired, current = _private(root / "desired.json"), _private(root / "current.json")
    actions = observed_actions(desired, current, selected["source_revision"])
    if any(action != "reused" for action in actions.values()):
        raise ValueError("Standalone release requires every selected component already deployed")
    manifest = observed_manifest(_private(root / "component-receipts.json"), selected, desired, current, actions)
    digest = _write(manifest, root / "manifest.json")
    return selected["release_id"], digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "publish"))
    parser.add_argument("--directory", type=Path)
    args = parser.parse_args()
    if args.action == "preflight":
        preflight(os.environ)
        return
    if args.directory is None:
        parser.error("publish requires --directory")
    from tests.e2e.product_onboarding.product_completion_observe import observe

    release_id, digest = publish(args.directory, os.environ, observer=observe)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"release_id={release_id}\nmanifest_sha256={digest}\n")
    print(f"Verified standalone release {release_id}; manifest SHA256 {digest}")


if __name__ == "__main__":
    main()
