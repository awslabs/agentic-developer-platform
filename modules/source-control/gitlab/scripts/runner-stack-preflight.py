#!/usr/bin/env python3
"""Reject incomplete reviewed runner release inputs before touching Terraform state."""

import argparse
import json
from pathlib import Path
import sys


RUNNERS = Path(__file__).resolve().parents[1] / "runners"
sys.path.insert(0, str(RUNNERS / "scripts"))
from build_artifacts import BuildError, bootstrap_base, release_inputs, verify_digest


def check(root, region, bucket):
    if not root.joinpath("versions.lock.json").is_file():
        raise BuildError("S2 runner release lock is missing")
    try:
        lock = json.loads(root.joinpath("versions.lock.json").read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise BuildError("S2 runner release lock is invalid") from error
    host, _ = release_inputs(lock, region, bucket)
    bootstrap_base(lock)
    template = root / "templates" / "job-user-data.sh.tftpl"
    if not template.is_file():
        raise BuildError("S2 host bootstrap is missing")
    verify_digest(template, host["bootstrap_sha256"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", required=True)
    parser.add_argument("--bucket", required=True)
    args = parser.parse_args()
    try:
        check(RUNNERS, args.region, args.bucket)
    except BuildError as error:
        parser.exit(1, f"Runner preflight refused: {error}\n")


if __name__ == "__main__":
    main()
