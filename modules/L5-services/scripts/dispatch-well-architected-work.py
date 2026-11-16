#!/usr/bin/env python3
"""Inspect or execute one admitted Well-Architected work item with consumers paused."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from l5_services.well_architected_dispatch_protocol import (
    request_from_inspection, validate_request, validate_response,
)

SPEC = importlib.util.spec_from_file_location(
    "wa_dispatch_worker_lifecycle", Path(__file__).with_name("worker-lifecycle.py")
)
LIFECYCLE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LIFECYCLE)
MAX_INPUT_BYTES = 65536
# Match the selected service's Terraform configuration. This command executes
# one transition; Transform's longer candidate invocation is a different contract.
FUNCTION_TIMEOUT_SECONDS = 25
RESPONSE_TIMEOUT_SECONDS = FUNCTION_TIMEOUT_SECONDS + 30


def private_input(path):
    if (not path.is_absolute() or path.is_symlink() or not path.is_file()
            or path.stat().st_mode & 0o077 or path.stat().st_size > MAX_INPUT_BYTES):
        raise ValueError("Input must be a bounded private absolute JSON file")
    return json.loads(path.read_text())


def save_receipt(path, value):
    descriptor, temporary = tempfile.mkstemp(prefix=".wa-dispatch-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(json.dumps(value, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def selection(args):
    return {
        "target": {"environment": args.environment, "account": args.account,
                   "role_arn": args.role_arn, "bucket": args.bucket},
        "release": {"source_sha": args.source_sha, "gateway_wheel_sha256": args.gateway_wheel_sha256,
                    "manifest_version": args.manifest_version},
    }


def stopped(observed, digest):
    if observed["mapping"] != "Disabled" or observed["rule"] != "DISABLED":
        raise ValueError("Work dispatch requires queue and repair consumers already disabled")
    if any(observed[name].get("CodeSha256") != digest
           or observed[name].get("LastUpdateStatus") != "Successful"
           or observed[name].get("State") != "Active"
           or not observed[name].get("RevisionId") for name in ("worker", "repair")):
        raise ValueError("Both workers must match the healthy immutable reviewed archive")
    if any(observed[name].get("Timeout") != FUNCTION_TIMEOUT_SECONDS for name in ("worker", "repair")):
        raise ValueError("Dispatch requires the canonical 25-second Well-Architected function budgets")


def unchanged(before, after):
    if any(before[name]["RevisionId"] != after[name]["RevisionId"] for name in ("worker", "repair")):
        raise ValueError("Installed runtime changed during dispatch")


def invoke_once(worker, request, response):
    previous = os.environ.get("AWS_MAX_ATTEMPTS")
    previous_mask = os.umask(0o077)
    os.environ["AWS_MAX_ATTEMPTS"] = "1"
    try:
        return LIFECYCLE.aws(
            "lambda", "invoke", "--function-name", worker, "--invocation-type", "RequestResponse",
            "--cli-read-timeout", str(RESPONSE_TIMEOUT_SECONDS), "--cli-connect-timeout", "10",
            "--cli-binary-format", "raw-in-base64-out", "--payload", json.dumps(request), str(response),
        )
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
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--request", type=Path, help="Private exact inspect or dispatch protocol JSON")
    source.add_argument("--inspection", type=Path, help="Private receipt from a ready inspection of this same installed release")
    parser.add_argument("--receipt", required=True, type=Path)
    args = parser.parse_args(argv)
    if (not args.receipt.is_absolute() or not args.receipt.parent.is_dir()
            or args.receipt.parent.stat().st_mode & 0o077):
        parser.error("Receipt must be absolute and inside an existing private directory (mode 0700)")
    response = args.receipt.with_name(args.receipt.name + ".lambda-response.json")
    if response.exists() or response.is_symlink():
        parser.error("Retain the original response and choose a new receipt path")
    try:
        descriptor = os.open(args.receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(descriptor)
    except FileExistsError:
        parser.error("Retain the original receipt and choose a new receipt path")
    receipt = {"command": "dispatch-well-architected-work", "service": "well_architected", **selection(args),
               "result": "failed", "invocation_requested": False,
               "native_acceptance": "not_evaluated", "release_qualification": "not_evaluated"}
    stage = "request"
    try:
        if args.inspection:
            inspection = private_input(args.inspection)
            if (inspection.get("command") != receipt["command"] or inspection.get("result") != "ready"
                    or any(inspection.get(key) != value for key, value in selection(args).items())):
                raise ValueError("Inspection differs from this target or immutable release")
            request = request_from_inspection(inspection["response"], inspection["request"])
        else:
            request = private_input(args.request)
        validate_request(request)
        receipt["request"] = request
        stage = "target_identity"
        LIFECYCLE.identity(args.account, args.role_arn)
        worker, repair = LIFECYCLE.functions(args.environment, "well_architected")
        uuid = LIFECYCLE.mapping(worker, args.environment, args.account, "well_architected")
        stage = "immutable_artifact"
        _, _, digest = LIFECYCLE.manifest_for(args.bucket, args.source_sha, args.gateway_wheel_sha256, args.manifest_version)
        stage = "paused_runtime"
        initial = LIFECYCLE.state(args.environment, worker, repair, uuid)
        stopped(initial, digest)
        receipt["scope"] = LIFECYCLE.scope_readback(args.environment, args.account, worker, repair, initial, "well_architected")
        stage = "runtime_readiness"
        LIFECYCLE.verify_runtime(worker, repair, "well_architected")
        receipt["database_readiness"] = LIFECYCLE.verify_database_runtime(worker, repair, "well_architected")
        before = LIFECYCLE.state(args.environment, worker, repair, uuid)
        stopped(before, digest)
        unchanged(initial, before)
        stage = "selected_invocation"
        receipt["invocation_requested"] = True
        # Write the original identity before the request can execute. A lost
        # response is never retried here; inspect this retained work afterwards.
        save_receipt(args.receipt, receipt)
        invoked = invoke_once(worker, request, response)
        stage = "selected_response"
        if (invoked.get("StatusCode") != 200 or invoked.get("FunctionError")
                or response.stat().st_size > MAX_INPUT_BYTES):
            raise ValueError("No verified worker response; inspect the original work")
        receipt["response"] = validate_response(json.loads(response.read_text()), request)
        receipt["result"] = receipt["response"]["outcome"]
    except (ValueError, RuntimeError, KeyError, TypeError, OSError, subprocess.CalledProcessError) as error:
        receipt.update(result="failed", failure=type(error).__name__, failure_stage=stage)
    finally:
        if "uuid" in locals() and "digest" in locals():
            try:
                final = LIFECYCLE.state(args.environment, worker, repair, uuid)
                receipt["observed"] = LIFECYCLE.receipt_state(final)
                stopped(final, digest)
                if "initial" in locals():
                    unchanged(initial, final)
            except (ValueError, RuntimeError, KeyError, TypeError, OSError, subprocess.CalledProcessError):
                receipt.update(result="failed", failure_stage="final_paused_runtime")
        save_receipt(args.receipt, receipt)
    return 0 if receipt["result"] in {"ready", "noop", "worker_completed"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
