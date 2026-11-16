"""Verify a sealed campaign before its independent scheduled artifact retirement."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path

import campaign
import checkpoint_store
import finalize
import finalize_artifacts
import optional_workload_cleanup
import optional_resource_cleanup
import source_reader
import shared_state_source
import retained_read_source
import disabled_mode_source
import workload_cleanup


def handoff(store, campaign_id, revision, plan_path=None, source_config=None,
            mode="scheduled", action="probe"):
    finalize.event_gate(mode)
    _, _, record = finalize.get_registered("finalizer", allow_expired=True)
    binding = record.get("campaign")
    if (not isinstance(binding, dict) or binding.get("campaign_id") != campaign_id or
            binding.get("source_revision") != revision):
        raise ValueError("registered artifact pilot differs from sealed campaign")
    sealed = store.verify_chain(campaign_id, revision, -1)
    raw = store._read(campaign_id, revision, "initial")
    if hashlib.sha256(raw).hexdigest() != sealed:
        raise ValueError("sealed campaign changed before cleanup")
    try:
        snapshot = json.loads(raw)
        files = snapshot["files"]
        launch_raw = base64.b64decode(files["launch.json"], validate=True)
        launch = json.loads(launch_raw)
        manifest_raw = base64.b64decode(files["manifest.json"], validate=True)
        manifest = json.loads(manifest_raw)
        frozen = json.loads(base64.b64decode(files["frozen.json"], validate=True))
        limits = json.loads(base64.b64decode(files["approved-limits.json"], validate=True))
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("sealed campaign launch is invalid") from error
    if (snapshot.get("campaign_id") != campaign_id or snapshot.get("revision") != revision or
            launch.get("campaign_id") != campaign_id or launch.get("revision") != revision or
            manifest.get("campaign_id") != campaign_id or manifest.get("source_revision") != revision or
            hashlib.sha256(launch_raw).hexdigest() != binding["launch_sha256"] or
            launch.get("frozen_sha256") != campaign._digest(frozen) or
            launch.get("limits_sha256") != campaign._digest(limits) or
            limits.get("approved") is not True or
            finalize.timestamp(launch["expires_at"]) != finalize.timestamp(record["expires_at"])):
        raise ValueError("sealed campaign and registered artifact expiry differ")
    manifest_digest = hashlib.sha256(manifest_raw).hexdigest()
    request = record.get("finalization_requested")
    if request and request["reason"] == "normal_completion" and (
            request["pilot"]["manifest_sha256"] != manifest_digest):
        raise ValueError("normal completion differs from sealed campaign manifest")
    if (plan_path is not None and action == "probe" and request is None and
            finalize.timestamp(record["expires_at"]) > finalize_artifacts.now()):
        plan = json.loads(Path(plan_path).read_text())
        proof = source_reader.completed_pilot(manifest, plan, os.environ.get("GITHUB_RUN_ID"))
        if proof is not None:
            scope, previous, current = finalize_artifacts.registered(binding, record["expires_at"])
            if (not current.get("finalization_requested") and
                    finalize.timestamp(current["expires_at"]) > finalize_artifacts.now()):
                current["finalization_requested"] = {
                    "reason": "normal_completion", "at": finalize_artifacts.now().isoformat(),
                    "pilot": {**proof, "manifest_sha256": manifest_digest}}
                finalize.save(scope, previous, current)
    def retire_workloads():
        _, _, current = finalize_artifacts.registered(binding, record["expires_at"])
        for observer, field in ((shared_state_source, "shared_state_baseline_sha256"),
                                (retained_read_source, retained_read_source.FIELD),
                                (disabled_mode_source, disabled_mode_source.FIELD)):
            baseline = observer.before_cleanup(source_config, store, current)
            if baseline is not None:
                scope, previous, current = finalize_artifacts.registered(binding, record["expires_at"])
                if current.get(field, baseline) != baseline:
                    raise ValueError("cleanup observation baseline differs from protected cleanup binding")
                if field not in current:
                    current[field] = baseline
                    finalize.save(scope, previous, current)
                _, _, current = finalize_artifacts.registered(binding, record["expires_at"])
                if current.get(field) != baseline:
                    raise ValueError("cleanup observation baseline publication was not confirmed")
        workload_cleanup.campaign_jobs(source_config, store, campaign_id, revision,
                                       binding, record["expires_at"])
        scope, _, current = finalize_artifacts.registered(binding, record["expires_at"])
        optional_workload_cleanup.campaign_deployments(source_config, store, campaign_id, revision,
                                                     scope, current, binding, record["expires_at"])
        return optional_resource_cleanup.campaign_resources(source_config, store, campaign_id, revision,
                                                           scope, current, binding, record["expires_at"], mode=mode)

    finalize_artifacts.run(mode, action, expected_campaign=binding,
                           expected_expiry=record["expires_at"],
                           retire_workloads=retire_workloads if source_config is not None else None)


def main():
    parser = argparse.ArgumentParser(description="Reconcile sealed campaign completion or expiry with artifact cleanup")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--plan", type=Path, help="Enable normal completion using the frozen acceptance inventory")
    parser.add_argument("--source-config", type=Path, help="Private sealed worker source selection for Job cleanup")
    parser.add_argument("--mode", choices=("scheduled", "manual"), default="scheduled")
    parser.add_argument("--action", choices=("probe", "abort", "failure"), default="probe")
    args = parser.parse_args()
    if (args.campaign_id != os.environ.get("ADP_DEVLAKE_CAMPAIGN_ID") or
            args.revision != os.environ.get("ADP_DEVLAKE_CAMPAIGN_REVISION")):
        raise ValueError("protected campaign cleanup selection differs")
    source_config = None
    if args.source_config is not None:
        path = args.source_config.resolve()
        if (path.is_relative_to(Path(__file__).resolve().parents[4]) or
                not path.is_file() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077):
            raise ValueError("worker cleanup source configuration must be private and outside the repository")
        source_config = json.loads(path.read_text())
    handoff(checkpoint_store.Store(args.config), args.campaign_id, args.revision, args.plan, source_config,
            args.mode, args.action)


if __name__ == "__main__":
    main()
