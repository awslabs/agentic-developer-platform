#!/usr/bin/env python3
"""Invoke one admitted Transform candidate without starting queue/repair consumers."""

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from l5_services.workers.transform_candidate_dispatch import request_from_observation, validate_response

SPEC = importlib.util.spec_from_file_location("candidate_worker_lifecycle", Path(__file__).with_name("worker-lifecycle.py"))
LIFECYCLE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LIFECYCLE)


def stopped(observed, digest):
    if observed["mapping"] != "Disabled" or observed["rule"] != "DISABLED":
        raise ValueError("Candidate dispatch requires queue and repair consumers already disabled")
    if any(observed[name].get("CodeSha256") != digest
           or observed[name].get("LastUpdateStatus") != "Successful"
           or observed[name].get("State") != "Active" for name in ("worker", "repair")):
        raise ValueError("Candidate dispatch requires matching healthy reviewed worker archives")
    if observed["worker"].get("Timeout", 0) < 300:
        raise ValueError("Candidate dispatch requires the installed five-minute worker budget")


def invoke_once(worker, request, response):
    previous = os.environ.get("AWS_MAX_ATTEMPTS")
    previous_mask = os.umask(0o077)
    os.environ["AWS_MAX_ATTEMPTS"] = "1"
    try:
        return LIFECYCLE.aws("lambda", "invoke", "--function-name", worker,
                             "--invocation-type", "RequestResponse", "--cli-read-timeout", "330",
                             "--cli-connect-timeout", "10", "--cli-binary-format", "raw-in-base64-out",
                             "--payload", json.dumps(request), str(response))
    finally:
        os.umask(previous_mask)
        if previous is None:
            os.environ.pop("AWS_MAX_ATTEMPTS", None)
        else:
            os.environ["AWS_MAX_ATTEMPTS"] = previous


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("environment", "account", "role-arn", "bucket", "source-sha", "gateway-wheel-sha256", "manifest-version"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--candidate-observation", required=True, type=Path,
                        help="Private JSON response from the owner's GET operator-qualification/{operation_id}")
    parser.add_argument("--receipt", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.receipt.exists():
        parser.error("Use a new private receipt path; retain the original dispatch receipt")
    receipt = {"action": "dispatch-transform-candidate", "service": "transform", "result": "failed",
               "qualified": False, "normal_run_admitted": False, "candidate_invocation_requested": False}
    stage = "target_identity"
    try:
        # Current AWS credentials must match the explicitly selected operator or
        # protected deployment role. This command never assumes another role.
        LIFECYCLE.identity(args.account, args.role_arn)
        worker, repair = LIFECYCLE.functions(args.environment, "transform")
        uuid = LIFECYCLE.mapping(worker, args.environment, args.account, "transform")
        stage = "immutable_artifact"
        _, _, digest = LIFECYCLE.manifest_for(args.bucket, args.source_sha, args.gateway_wheel_sha256, args.manifest_version)
        stage = "paused_runtime"
        initial = LIFECYCLE.state(args.environment, worker, repair, uuid)
        stopped(initial, digest)
        receipt["scope"] = LIFECYCLE.scope_readback(args.environment, args.account, worker, repair, initial, "transform")
        stage = "runtime_readiness"
        LIFECYCLE.verify_runtime(worker, repair, "transform")
        receipt["database_readiness"] = LIFECYCLE.verify_database_runtime(worker, repair, "transform")
        stage = "retained_candidate"
        if args.candidate_observation.stat().st_size > 1024 * 1024:
            raise ValueError("Candidate observation exceeds the bounded input size")
        request = request_from_observation(json.loads(args.candidate_observation.read_text()))
        receipt["request"] = request
        # Recheck after read-only preflight. Infrastructure APIs here never
        # change queue/rule state, function configuration or provider policies.
        before = LIFECYCLE.state(args.environment, worker, repair, uuid)
        stopped(before, digest)
        if any(before[name].get("RevisionId") != initial[name].get("RevisionId") for name in ("worker", "repair")):
            raise ValueError("Installed runtime changed during candidate preflight")
        args.receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        response = args.receipt.with_name(args.receipt.name + ".lambda-response.json")
        if response.exists():
            raise ValueError("Use a new private dispatch receipt path; retain any original response")
        # Write intent before the effect. A failed/uncertain invocation is never
        # retried automatically; inspect the original owner operation instead.
        stage = "candidate_invocation"
        receipt["candidate_invocation_requested"] = True
        args.receipt.write_text(json.dumps(receipt, indent=2) + "\n")
        os.chmod(args.receipt, 0o600)
        invoked = invoke_once(worker, request, response)
        stage = "candidate_response"
        if invoked.get("StatusCode") != 200 or invoked.get("FunctionError") or response.stat().st_size > 16384:
            raise ValueError("Candidate invocation lacks a verified response; observe the original operation")
        receipt["candidate"] = validate_response(json.loads(response.read_text()), request)
        receipt["result"] = "observed" if receipt["candidate"]["state"] == "succeeded" else "incomplete"
    except (ValueError, RuntimeError, KeyError, TypeError, OSError, subprocess.CalledProcessError) as error:
        receipt.update(failure=type(error).__name__, failure_stage=stage)
    finally:
        if "uuid" in locals() and "digest" in locals():
            try:
                final = LIFECYCLE.state(args.environment, worker, repair, uuid)
                receipt["observed"] = LIFECYCLE.receipt_state(final)
                stopped(final, digest)
            except (ValueError, RuntimeError, KeyError, OSError, subprocess.CalledProcessError):
                receipt.update(result="failed", failure_stage="final_paused_runtime")
        args.receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        args.receipt.write_text(json.dumps(receipt, indent=2) + "\n")
        os.chmod(args.receipt, 0o600)
    return 0 if receipt["result"] == "observed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
