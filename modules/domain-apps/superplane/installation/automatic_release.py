"""Consume the protected dev preflight and run a fenced, scoped release."""

import argparse
import contextlib
import json
import os
import re
import sys
from pathlib import Path

from .automatic_migration import migrate_under_claim
from .config import Refusal, load, require, validate
from .migration_preflight import applicable_migrations, prepare
from .release_fence import ReleaseFence
from .recovery_journal import RecoveryJournal, retain
from .runner import Installer, local_lock
from releases.release_artifact import verify_files


def scoped_components(selected):
    require(
        set(selected)
        <= {
            "api",
            "controller",
            "monitor",
            "executor",
            "paid-worker",
            "skypilot",
            "domain",
            "migrations",
            "gateway",
            "cli",
            "worker",
        },
        "Automatic release selection is invalid",
    )
    components = [
        component
        for component in selected
        if component
        in {"api", "controller", "monitor", "executor", "paid-worker", "skypilot"}
    ]
    require(
        components or "domain" in selected and "migrations" not in selected,
        "Automatic release has no compatible scoped rollout",
    )
    return components or ["domain"]


def observe_schema(installer):
    database = installer.json(
        installer.kube(
            "exec",
            "deployment/superplane-api",
            "-n",
            installer.env["namespace"],
            "--",
            "python",
            "-m",
            "app.installation",
            "database",
        )
    )
    require(
        database.get("revision") == installer.lock["schema"]["observed"]["head"]
        and database.get("schema") == installer.env["database"]["schema"]
        and database.get("database") == installer.env["database"]["database"],
        "Installed API schema is not compatible with the selected release",
    )
    installer.receipt["schema_readback"] = {
        "revision": database["revision"],
        "schema": database["schema"],
        "database": database["database"],
    }


def promote(
    directory,
    environment_path,
    source_sha,
    lock_sha256,
    selected,
    preflight_path,
    output,
    token,
    *,
    account,
    region,
    replay=False,
    resume_run=None,
    confirm_stopped=None,
):
    require(not (replay and resume_run), "Choose replay or original-attempt recovery")
    require(
        not resume_run or resume_run == confirm_stopped,
        "Recovery requires confirmation that the original runner and children stopped",
    )
    require(bool(token), "Authenticated release verification token is required")
    applicable = applicable_migrations(selected)
    require(
        "skypilot" not in applicable or "skypilot" in selected,
        "SkyPilot migration requires an explicitly selected verified candidate",
    )
    require(
        "superplane" not in applicable or "api" in selected,
        "Automatic migration requires a compatible API rollout in the same attempt",
    )
    components = scoped_components(selected)
    require(
        not output.is_symlink() and not (output / "receipt.json").exists(),
        "Automatic release output exists; recover the original attempt before retry",
    )
    expected = load(preflight_path)
    require(
        isinstance(expected, dict)
        and expected.get("source_revision") == source_sha
        and expected.get("lock_sha256") == lock_sha256
        and expected.get("applicable") == applicable
        and (
            not applicable
            or isinstance(expected.get("backup_evidence"), dict)
            and expected["backup_evidence"]
        ),
        "Migration preflight is not for this release",
    )
    delivery = load(directory / "delivery-receipt.json")
    require(
        isinstance(delivery, dict) and delivery.get("source_revision") == source_sha,
        "Delivery receipt is not for this release",
    )
    current = prepare(
        directory,
        environment_path,
        source_sha,
        lock_sha256,
        selected,
        output,
        account=account,
        region=region,
    )
    if applicable:
        require(
            isinstance(current.get("backup_evidence"), dict)
            and current["backup_evidence"],
            "Protected backup is missing at the mutation boundary",
        )
        for field in (
            "identifier",
            "source_identifier",
            "source_resource_id",
            "created_at",
        ):
            require(
                expected["backup_evidence"].get(field)
                and current["backup_evidence"].get(field)
                == expected["backup_evidence"][field],
                "Protected backup differs from the same-run preflight",
            )
    release = verify_files(directory, source_sha, lock_sha256)
    environment = load(environment_path)
    validate(
        environment,
        release,
        control_plane_only=environment.get("control_plane_only", False),
    )
    if not environment.get("paid_worker"):
        components = [
            component for component in components if component != "paid-worker"
        ] or ["domain"]
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(output.stat().st_mode & 0o077 == 0, "Release output must be private")
    with local_lock(output):
        installer = Installer(environment, release, output)
        if not resume_run:
            installer.verify_deployment_identity()
            fence = ReleaseFence(installer)
            promotion, _ = fence.read()
            if (
                replay
                or promotion is not None
                and promotion["source_revision"] == source_sha
                and promotion["run_id"] != installer.run_id
            ):
                return fence.replay_verified(selected, delivery)
        if resume_run:
            journal = RecoveryJournal(installer, resume_run)
            journal.restore(confirm_stopped)
            require(
                installer.receipt.get("delivery_receipt") == delivery,
                "Recovery delivery differs from the original attempt",
            )
            require(
                installer.reconcile_lock_attempt(), "Original recovery lock is absent"
            )
            installer.target()
            installer.secrets()
            claim = contextlib.nullcontext()
        else:
            retain(installer)
            installer.preflight()
            claim = installer.exclusive()
        with claim:
            installer.begin_promotion(selected)
            installer.receipt["delivery_receipt"] = delivery
            if applicable:
                installer.receipt["backup_evidence"] = current["backup_evidence"]
            installer.save()
            if applicable:
                migrate_under_claim(installer, selected)
            if "superplane" not in applicable:
                installer.phase(
                    "schema-readback",
                    lambda: observe_schema(installer),
                    preserve_stage=bool(resume_run),
                )
            installer.scoped_release(components, token)
            ReleaseFence(installer).finalize(selected)
            if resume_run:
                installer.release_lock(installer.receipt["remote_lock"])
    return installer.receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--environment", required=True, type=Path)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--selected", required=True)
    parser.add_argument("--preflight", required=True, type=Path)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--resume-run")
    parser.add_argument("--confirm-stopped")
    args = parser.parse_args()
    try:
        require(
            re.fullmatch(r"[a-f0-9]{40}", args.source_sha),
            "Automatic release source revision is invalid",
        )
        promote(
            args.directory,
            args.environment,
            args.source_sha,
            args.expected_sha256,
            json.loads(args.selected),
            args.preflight,
            args.output,
            os.environ.get("SUPERPLANE_VERIFICATION_TOKEN", ""),
            account=args.account,
            region=args.region,
            replay=args.replay,
            resume_run=args.resume_run,
            confirm_stopped=args.confirm_stopped,
        )
    except (Refusal, OSError, ValueError) as error:
        print(f"Automatic release refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
