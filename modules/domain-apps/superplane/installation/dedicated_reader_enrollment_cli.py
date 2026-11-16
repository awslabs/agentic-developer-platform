"""Thin normal Installer CLI for initial, paused dedicated reader enrollment."""

import argparse
import json
import re
from pathlib import Path

from .config import Refusal, digest, load, require, validate
from .dedicated_reader_enrollment import (
    apply_locked,
    observe,
    plan,
    prepare_prerequisites,
)
from .runner import Installer, atomic, local_lock
from .workspace_policy_extension import require_lock


def locked(installer, action):
    if installer.receipt.get("remote_lock") or installer.receipt.get("lock_attempt"):
        require_lock(installer)
        result = action()
        installer.release_lock(installer.receipt["remote_lock"])
        return result
    with installer.exclusive():
        return action()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True, type=Path)
    parser.add_argument("--release-lock", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--terraform-sha256")
    parser.add_argument("--qualification-sha256")
    parser.add_argument("--approved-plan-sha256")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare-prerequisites", action="store_true")
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--observe", action="store_true")
    args = parser.parse_args(argv)
    try:
        env, release = load(args.environment), load(args.release_lock)
        require(
            env.get("control_plane_only") is True,
            "Reader enrollment requires management inputs",
        )
        validate(env, release, control_plane_only=True)
        with local_lock(args.output):
            installer = Installer(
                env, release, args.output.resolve(), control_plane_only=True
            )
            existing = args.output / "receipt.json"
            if existing.exists():
                previous = load(existing)
                require(
                    previous.get("version") == 1
                    and previous.get("installation_id") == installer.owner
                    and digest(previous.get("environment")) == digest(installer.env)
                    and digest(previous.get("release_lock")) == installer.release
                    and re.fullmatch(r"[a-f0-9]{16}", previous.get("run_id", "")),
                    "Reader receipt belongs to another original installation or source",
                )
                require(
                    args.apply or args.observe or args.prepare_prerequisites,
                    "Reader plan output already exists; choose a new directory",
                )
                installer.receipt, installer.run_id = previous, previous["run_id"]
            else:
                require(
                    not (args.apply or args.observe),
                    "Apply or observe requires the original planned receipt",
                )
            installer.target()
            plan_path = args.output / "reader-enrollment-plan.json"
            if args.prepare_prerequisites:
                require(bool(args.terraform_sha256), "Pin the reviewed Terraform apply")
                result = locked(
                    installer,
                    lambda: prepare_prerequisites(installer, args.terraform_sha256),
                )
            elif args.apply or args.observe:
                value = load(plan_path)
                require(
                    bool(args.approved_plan_sha256),
                    "Pass the exact reviewed reader plan hash",
                )
                action = observe if args.observe else apply_locked
                result = locked(
                    installer,
                    lambda: action(installer, value, args.approved_plan_sha256),
                )
            else:
                require(
                    bool(args.qualification_sha256 and args.terraform_sha256),
                    "Pin the reviewed image and Terraform qualifications",
                )
                value = plan(
                    installer, args.qualification_sha256, args.terraform_sha256
                )
                atomic(plan_path, value)
                installer.receipt["status"] = "reader-enrollment-planned"
                installer.receipt["reader_plan_sha256"] = digest(value)
                installer.save()
                result = {
                    "state": "planned",
                    "plan": str(plan_path),
                    "plan_sha256": digest(value),
                }
            print(
                json.dumps({"receipt": str(installer.receipt_path), "result": result})
            )
        return 0
    except Refusal as exc:
        print(json.dumps({"state": "refused", "reason": str(exc)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
