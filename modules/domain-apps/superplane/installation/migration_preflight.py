"""Read-only dev migration prerequisites from the exact release artifact."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from .config import Refusal, load, require, validate
from .runner import Installer
from releases.release_artifact import verify_files


def applicable_migrations(selected):
    require(
        isinstance(selected, list)
        and all(isinstance(item, str) for item in selected)
        and len(selected) == len(set(selected)),
        "Migration selection is invalid",
    )
    return [
        component
        for component, inputs in (
            ("superplane", {"api", "migrations"}),
            ("skypilot", {"skypilot", "migrations"}),
        )
        if inputs.intersection(selected)
    ]


def prepare(
    directory,
    environment_path,
    source_sha,
    lock_sha256,
    selected,
    output,
    *,
    account,
    region,
):
    require(
        re.fullmatch(r"[a-f0-9]{40}", source_sha)
        and subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        == source_sha,
        "Migration source differs from the checked-out release",
    )
    require(
        re.fullmatch(r"[a-f0-9]{64}", lock_sha256),
        "Migration requires the same-run lock digest",
    )
    lock = verify_files(directory, source_sha, lock_sha256)
    environment = load(environment_path)
    validate(
        environment,
        lock,
        control_plane_only=environment.get("control_plane_only", False),
    )
    require(
        environment["environment"] == "dev"
        and environment["account_id"] == account
        and environment["region"] == region,
        "Automatic migration environment differs from the protected dev target",
    )
    require(
        environment["database"]["schema"] != environment["database"]["skypilot_schema"],
        "Superplane and SkyPilot require separate schemas",
    )
    applicable = applicable_migrations(selected)
    result = {
        "source_revision": source_sha,
        "lock_sha256": lock_sha256,
        "applicable": applicable,
    }
    if applicable:
        output.mkdir(parents=True, exist_ok=True, mode=0o700)
        installer = Installer(environment, lock, output)
        installer.verify_deployment_identity()
        installer.backup_evidence()
        result["backup_evidence"] = installer.receipt["backup_evidence"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--environment", required=True, type=Path)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--selected", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = prepare(
            args.directory,
            args.environment,
            args.source_sha,
            args.expected_sha256,
            json.loads(args.selected),
            args.output,
            account=args.account,
            region=args.region,
        )
        args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
        (args.output / "migration-preflight.json").write_text(
            json.dumps(result, sort_keys=True) + "\n"
        )
    except (Refusal, OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Migration preflight refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
