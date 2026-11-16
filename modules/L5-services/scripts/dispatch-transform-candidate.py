#!/usr/bin/env python3
"""Invoke one admitted Transform candidate without starting queue/repair consumers."""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from l5_services.transform_candidate_protocol import (
    REQUEST_KEY,
    original_deadline,
    request_from_observation,
    validate_response,
)

SPEC = importlib.util.spec_from_file_location(
    "candidate_worker_lifecycle", Path(__file__).with_name("worker-lifecycle.py")
)
LIFECYCLE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LIFECYCLE)

PREFIX = "l5/transform/candidate-dispatch"
MAX_HANDOFF_BYTES = 1024 * 1024


def now():
    return datetime.now(UTC)


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def save_receipt(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(json.dumps(value, indent=2) + "\n")


def object_ref(key, version, raw):
    if not isinstance(version, str) or version in {"", "None", "null"}:
        raise ValueError("Candidate evidence requires versioned storage")
    return {
        "key": key,
        "version_id": version,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def read_object(bucket, key, version=None):
    """Bound the read and pin HEAD/GET to the same immutable object version."""
    select = ("--version-id", version) if version else ()
    head = LIFECYCLE.aws(
        "s3api", "head-object", "--bucket", bucket, "--key", key, *select
    )
    size = head.get("ContentLength")
    if type(size) is not int or not 0 < size <= MAX_HANDOFF_BYTES:
        raise ValueError("Candidate evidence exceeds the bounded input size")
    pinned = object_ref(key, head.get("VersionId"), b"")["version_id"]
    if version and pinned != version:
        raise ValueError("Candidate evidence storage version changed")
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "private.json"
        result = LIFECYCLE.aws(
            "s3api",
            "get-object",
            "--bucket",
            bucket,
            "--key",
            key,
            "--version-id",
            pinned,
            "--range",
            f"bytes=0-{MAX_HANDOFF_BYTES}",
            str(path),
        )
        raw = path.read_bytes()
    if result.get("VersionId") != pinned or len(raw) != size:
        raise ValueError("Candidate evidence differs from its pinned readback")
    return raw, object_ref(key, pinned, raw)


def write_once(bucket, key, raw):
    """An uncertain conditional write is never treated as permission to invoke."""
    previous = os.environ.get("AWS_MAX_ATTEMPTS")
    os.environ["AWS_MAX_ATTEMPTS"] = "1"
    try:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "private.json"
            path.write_bytes(raw)
            os.chmod(path, 0o600)
            result = LIFECYCLE.aws(
                "s3api",
                "put-object",
                "--bucket",
                bucket,
                "--key",
                key,
                "--body",
                str(path),
                "--if-none-match",
                "*",
            )
        ref = object_ref(key, result.get("VersionId"), raw)
        observed, readback = read_object(bucket, key, ref["version_id"])
        if observed != raw or readback != ref:
            raise ValueError("Candidate evidence write lacks exact versioned readback")
        return ref
    finally:
        if previous is None:
            os.environ.pop("AWS_MAX_ATTEMPTS", None)
        else:
            os.environ["AWS_MAX_ATTEMPTS"] = previous


def selection(args):
    return {
        "target": {
            "environment": args.environment,
            "account": args.account,
            "role_arn": args.role_arn,
            "bucket": args.bucket,
        },
        "release": {
            "source_sha": args.source_sha,
            "gateway_wheel_sha256": args.gateway_wheel_sha256,
            "manifest_version": args.manifest_version,
        },
    }


def retained_handoff(args):
    if (
        LIFECYCLE.aws("s3api", "get-bucket-versioning", "--bucket", args.bucket).get(
            "Status"
        )
        != "Enabled"
    ):
        raise ValueError("Candidate dispatch requires enabled evidence versioning")
    if args.candidate_handoff_ref:
        ref = json.loads(args.candidate_handoff_ref)
        if (
            not isinstance(ref, dict)
            or set(ref) != {"key", "version_id", "sha256"}
            or not isinstance(ref["sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", ref["sha256"])
            or ref["key"] != f"{PREFIX}/observations/{ref['sha256']}.json"
            or not isinstance(ref["version_id"], str)
            or ref["version_id"] in {"", "None", "null"}
        ):
            raise ValueError("Expected the exact private handoff reference")
        raw, observed = read_object(args.bucket, ref["key"], ref["version_id"])
        if observed != ref:
            raise ValueError("Candidate handoff differs from the selected digest")
        handoff = json.loads(raw)
    else:
        if args.candidate_observation.stat().st_size > MAX_HANDOFF_BYTES:
            raise ValueError("Candidate observation exceeds the bounded input size")
        handoff = {
            "schema": "transform-candidate-handoff/v1",
            **selection(args),
            "observation": json.loads(args.candidate_observation.read_text()),
        }
        raw = encoded(handoff)
        if len(raw) > MAX_HANDOFF_BYTES:
            raise ValueError("Candidate handoff exceeds the bounded input size")
        ref = None
    if (
        not isinstance(handoff, dict)
        or set(handoff) != {"schema", "target", "release", "observation"}
        or handoff["schema"] != "transform-candidate-handoff/v1"
        or any(handoff[field] != value for field, value in selection(args).items())
    ):
        raise ValueError(
            "Candidate handoff differs from the protected target or immutable release"
        )
    request = request_from_observation(handoff["observation"])
    original_deadline(handoff["observation"]["selection"], now())
    if ref is None:
        key = f"{PREFIX}/observations/{hashlib.sha256(raw).hexdigest()}.json"
        try:
            ref = write_once(args.bucket, key, raw)
        except subprocess.CalledProcessError:
            # Reusing identical staged bytes is harmless. Invocation authority
            # comes only from the separate, never-reused operation claim.
            existing, ref = read_object(args.bucket, key)
            if existing != raw:
                raise ValueError("Retained handoff bytes differ") from None
    return handoff, request, ref


def claim_invocation(args, request, handoff, ref, receipt):
    # Exclude the request hash, release and workflow attempt from the key: a
    # changed request/release/job cannot acquire another send for this operation.
    identity = {
        key: value
        for key, value in request[REQUEST_KEY].items()
        if key != "request_sha256"
    }
    operation_digest = hashlib.sha256(encoded(identity)).hexdigest()
    key = f"{PREFIX}/invocations/{operation_digest}.json"
    outcome_key = f"{PREFIX}/outcomes/{operation_digest}/{uuid.uuid4()}.json"
    receipt["invocation_claim_key"] = key
    claim = {
        "schema": "transform-candidate-invocation/v1",
        **selection(args),
        "request": request,
        "observation_ref": ref,
        "admitted_at": handoff["observation"]["selection"]["admitted_at"],
        "deadline_at": handoff["observation"]["selection"]["deadline_at"],
        "outcome_key": outcome_key,
        "workflow_run_id": os.environ.get("GITHUB_RUN_ID"),
        "workflow_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "claimed_at": now().isoformat(),
        "qualified": False,
        "normal_run_admitted": False,
    }
    try:
        receipt["invocation_claim"] = write_once(args.bucket, key, encoded(claim))
    except (ValueError, OSError, subprocess.CalledProcessError):
        try:
            _, receipt["existing_or_uncertain_invocation_claim"] = read_object(
                args.bucket, key
            )
        except (ValueError, OSError, subprocess.CalledProcessError):
            pass
        raise
    return outcome_key


def stopped(observed, digest):
    if observed["mapping"] != "Disabled" or observed["rule"] != "DISABLED":
        raise ValueError(
            "Candidate dispatch requires queue and repair consumers already disabled"
        )
    if any(
        observed[name].get("CodeSha256") != digest
        or observed[name].get("LastUpdateStatus") != "Successful"
        or observed[name].get("State") != "Active"
        for name in ("worker", "repair")
    ):
        raise ValueError(
            "Candidate dispatch requires matching healthy reviewed worker archives"
        )
    if observed["worker"].get("Timeout", 0) < 300:
        raise ValueError(
            "Candidate dispatch requires the installed five-minute worker budget"
        )


def invoke_once(worker, request, response):
    previous = os.environ.get("AWS_MAX_ATTEMPTS")
    previous_mask = os.umask(0o077)
    os.environ["AWS_MAX_ATTEMPTS"] = "1"
    try:
        return LIFECYCLE.aws(
            "lambda",
            "invoke",
            "--function-name",
            worker,
            "--invocation-type",
            "RequestResponse",
            "--cli-read-timeout",
            "330",
            "--cli-connect-timeout",
            "10",
            "--cli-binary-format",
            "raw-in-base64-out",
            "--payload",
            json.dumps(request),
            str(response),
        )
    finally:
        os.umask(previous_mask)
        if previous is None:
            os.environ.pop("AWS_MAX_ATTEMPTS", None)
        else:
            os.environ["AWS_MAX_ATTEMPTS"] = previous


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "environment",
        "account",
        "role-arn",
        "bucket",
        "source-sha",
        "gateway-wheel-sha256",
        "manifest-version",
    ):
        parser.add_argument("--" + name, required=True)
    candidate = parser.add_mutually_exclusive_group(required=True)
    candidate.add_argument(
        "--candidate-observation",
        type=Path,
        help="Private JSON response from the owner's GET operator-qualification/{operation_id}",
    )
    candidate.add_argument(
        "--candidate-handoff-ref",
        help="JSON key/version_id/sha256 of the private retained handoff",
    )
    parser.add_argument("--receipt", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.receipt.exists():
        parser.error(
            "Use a new private receipt path; retain the original dispatch receipt"
        )
    receipt = {
        "action": "dispatch-transform-candidate",
        "service": "transform",
        "result": "failed",
        "qualified": False,
        "normal_run_admitted": False,
        "candidate_invocation_requested": False,
    }
    stage = "target_identity"
    try:
        # Current AWS credentials must match the explicitly selected operator or
        # protected deployment role. This command never assumes another role.
        LIFECYCLE.identity(args.account, args.role_arn)
        stage = "retained_candidate"
        handoff, request, ref = retained_handoff(args)
        receipt.update(request=request, observation_ref=ref, **selection(args))
        worker, repair = LIFECYCLE.functions(args.environment, "transform")
        uuid = LIFECYCLE.mapping(worker, args.environment, args.account, "transform")
        stage = "immutable_artifact"
        _, _, digest = LIFECYCLE.manifest_for(
            args.bucket,
            args.source_sha,
            args.gateway_wheel_sha256,
            args.manifest_version,
        )
        stage = "paused_runtime"
        initial = LIFECYCLE.state(args.environment, worker, repair, uuid)
        stopped(initial, digest)
        receipt["scope"] = LIFECYCLE.scope_readback(
            args.environment, args.account, worker, repair, initial, "transform"
        )
        stage = "runtime_readiness"
        LIFECYCLE.verify_runtime(worker, repair, "transform")
        receipt["database_readiness"] = LIFECYCLE.verify_database_runtime(
            worker, repair, "transform"
        )
        # Recheck after read-only preflight. Infrastructure APIs here never
        # change queue/rule state, function configuration or provider policies.
        before = LIFECYCLE.state(args.environment, worker, repair, uuid)
        stopped(before, digest)
        if any(
            before[name].get("RevisionId") != initial[name].get("RevisionId")
            for name in ("worker", "repair")
        ):
            raise ValueError("Installed runtime changed during candidate preflight")
        args.receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        response = args.receipt.with_name(args.receipt.name + ".lambda-response.json")
        if response.exists():
            raise ValueError(
                "Use a new private dispatch receipt path; retain any original response"
            )
        # The durable claim precedes every possible effect, including direct
        # operator commands. No workflow retry or new local receipt can reuse it.
        stage = "original_deadline"
        original_deadline(handoff["observation"]["selection"], now())
        stage = "durable_invocation_claim"
        outcome_key = claim_invocation(args, request, handoff, ref, receipt)
        stage = "original_deadline"
        original_deadline(handoff["observation"]["selection"], now())
        stage = "candidate_invocation"
        receipt["candidate_invocation_requested"] = True
        save_receipt(args.receipt, receipt)
        invoked = invoke_once(worker, request, response)
        stage = "candidate_response"
        if (
            invoked.get("StatusCode") != 200
            or invoked.get("FunctionError")
            or response.stat().st_size > 16384
        ):
            raise ValueError(
                "Candidate invocation lacks a verified response; observe the original operation"
            )
        receipt["candidate"] = validate_response(
            json.loads(response.read_text()), request
        )
        receipt["result"] = (
            "observed" if receipt["candidate"]["state"] == "succeeded" else "incomplete"
        )
    except (
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        OSError,
        subprocess.CalledProcessError,
    ) as error:
        receipt.update(failure=type(error).__name__, failure_stage=stage)
    finally:
        if "uuid" in locals() and "digest" in locals():
            try:
                final = LIFECYCLE.state(args.environment, worker, repair, uuid)
                receipt["observed"] = LIFECYCLE.receipt_state(final)
                stopped(final, digest)
            except (
                ValueError,
                RuntimeError,
                KeyError,
                OSError,
                subprocess.CalledProcessError,
            ):
                receipt.update(result="failed", failure_stage="final_paused_runtime")
        args.receipt.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        save_receipt(args.receipt, receipt)
        if "outcome_key" in locals():
            try:
                receipt["outcome_ref"] = write_once(
                    args.bucket, outcome_key, encoded(receipt)
                )
            except (ValueError, OSError, subprocess.CalledProcessError):
                receipt.update(result="failed", failure_stage="durable_outcome")
            save_receipt(args.receipt, receipt)
    return 0 if receipt["result"] == "observed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
