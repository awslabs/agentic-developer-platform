"""Recover only failed pricing finalization; preserve the deployed release attempt."""

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

WORKFLOW = ".github/workflows/gateway-pricing-recovery.yml"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def decode_receipt(archive):
    with zipfile.ZipFile(io.BytesIO(archive)) as packed:
        require(packed.namelist() == ["pricing-recovery.json"], "Unexpected pricing evidence members")
        require(packed.getinfo("pricing-recovery.json").file_size <= 65536, "Pricing evidence too large")
        return json.loads(packed.read("pricing-recovery.json"))


def original_release(api, run_id, attempt, source):
    run = api(f"actions/runs/{run_id}")
    require(
        run["path"] == ".github/workflows/gateway-deploy.yml"
        and run["head_branch"] == "main"
        and run["head_sha"] == source
        and run["status"] == "completed"
        and run["conclusion"] == "failure"
        and run["run_attempt"] == attempt,
        "Original Gateway release changed",
    )
    result = api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = result["jobs"]
    require(result["total_count"] == len(jobs), "Incomplete Gateway job inventory")
    failed = [j for j in jobs if j["conclusion"] not in ("success", "skipped")]
    require(
        len(failed) == 1 and failed[0]["name"] == "Verify and activate daily pricing" and failed[0]["conclusion"] == "failure",
        "Only failed pricing finalization can recover",
    )
    for name in (
        "Build and Deploy Backend",
        "Run Pending Migrations / migrate",
        "Post-deploy Smoke Test / Post-deploy smoke (real token)",
    ):
        require(
            sum(j["name"] == name and j["conclusion"] == "success" for j in jobs) == 1,
            "Gateway prerequisite did not succeed: " + name,
        )
    return failed[0]["id"]


def verify_recovery(api, gateway, reference, receipt, account):
    """A successful protected recovery supplements, never relabels, the failed run."""
    failed_job = original_release(api, gateway["run_id"], gateway["attempt"], gateway["source_revision"])
    run = api(f"actions/runs/{reference['run_id']}")
    require(
        run["path"] == WORKFLOW
        and run["head_branch"] == "main"
        and run["event"] == "workflow_dispatch"
        and run["head_sha"] == reference["workflow_revision"]
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and run["run_attempt"] == reference["attempt"] == 1,
        "Pricing recovery did not succeed",
    )
    require(
        receipt["schema_version"] == "gateway-pricing-recovery/v1"
        and receipt["status"] == "verified"
        and receipt["account_id"] == account
        and receipt["run_id"] == reference["run_id"]
        and receipt["run_attempt"] == reference["attempt"]
        and receipt["workflow_revision"] == reference["workflow_revision"]
        and receipt["original"]
        == {
            "run_id": gateway["run_id"],
            "attempt": gateway["attempt"],
            "failed_job_id": failed_job,
        }
        and receipt["source_revision"] == gateway["source_revision"]
        and receipt["image"] == gateway["image"]
        and receipt["schedule_enabled"] is True,
        "Pricing recovery evidence differs from the installed release",
    )
    refresh = receipt["refresh"]
    require(
        refresh["status"] == "published"
        and not refresh.get("failed_sources")
        and refresh.get("fresh_variants", 0) > 0
        and (not refresh.get("partial") or receipt["allow_partial_refresh"] is True),
        "Pricing recovery did not validate fresh coverage",
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--release-run", type=int, required=True)
    parser.add_argument("--release-source", required=True)
    parser.add_argument("--release-directory", type=Path, required=True)
    parser.add_argument("--allow-partial-refresh", action="store_true")
    parser.add_argument("--review-reference", required=True)
    parser.add_argument("--proof", type=Path, required=True)
    args = parser.parse_args()
    require(re.fullmatch(r"[0-9a-f]{40}", args.release_source), "Immutable source required")
    require(args.review_reference.strip(), "Source-gap review required")
    require(os.environ["GITHUB_RUN_ATTEMPT"] == "1", "Reconcile the original operation; do not replay")

    def api(path):
        return json.loads(subprocess.check_output(["gh", "api", "repos/" + os.environ["GITHUB_REPOSITORY"] + "/" + path], text=True))

    failed = original_release(api, args.release_run, 1, args.release_source)
    source = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=args.release_directory, text=True).strip()
    require(source == args.release_source, "Release checkout changed")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import boto3

    from deployment_evidence.store import EvidenceStore

    session = boto3.Session(region_name=os.environ["AWS_REGION"])
    account = session.client("sts").get_caller_identity()["Account"]
    require(account == os.environ["ACCOUNT_ID"], "Wrong deployment account")
    signed = EvidenceStore(s3=session.client("s3")).read(
        account=account,
        environment=os.environ["ENVIRONMENT"],
        region=os.environ["AWS_REGION"],
        repository=os.environ["GITHUB_REPOSITORY"],
        repository_id=int(os.environ["GITHUB_REPOSITORY_ID"]),
        run_id=args.release_run,
        attempt=1,
        kind="release",
        name="gateway-backend",
        workflow_path=".github/workflows/gateway-deploy.yml",
        workflow_revision=args.release_source,
    )
    require(signed is not None, "Original signed release missing")
    release = json.loads(signed[0])
    require(release["source_revision"] == source, "Signed source changed")
    image = f"{account}.dkr.ecr.{os.environ['AWS_REGION']}.amazonaws.com/adp-gateway@{release['image_digest']}"
    command = [
        sys.executable,
        str(args.release_directory.resolve() / "modules/gateway/scripts/pricing-rollout.py"),
        "finalize",
        "--account-id",
        account,
        "--environment",
        os.environ["ENVIRONMENT"],
        "--region",
        os.environ["AWS_REGION"],
        "--expected-image",
        image,
    ]
    if args.allow_partial_refresh:
        command.append("--allow-partial-refresh")
    # Use the release's canonical verifier. Explicit partial recovery retains all
    # source, schema, coverage, transport, queue, alarm and publication checks.
    result = subprocess.run(command, capture_output=True, text=True, timeout=1200)
    log = result.stdout + result.stderr
    args.proof.with_suffix(".log").write_text(log)
    print(log, end="", flush=True)
    require(result.returncode == 0, "Canonical pricing finalization failed; inspect retained log")
    refresh = [json.loads(line)["immediate_refresh"] for line in result.stdout.splitlines() if line.startswith('{"immediate_refresh":')]
    require(len(refresh) == 1, "Missing exact refresh result")
    rule = session.client("events").describe_rule(Name=f"bedrockgw-{os.environ['ENVIRONMENT']}-pricing-refresh-schedule")
    require(rule["State"] == "ENABLED", "Pricing schedule is not enabled")
    original_release(api, args.release_run, 1, source)
    proof = {
        "schema_version": "gateway-pricing-recovery/v1",
        "status": "verified",
        "account_id": account,
        "repository_id": int(os.environ["GITHUB_REPOSITORY_ID"]),
        "run_id": int(os.environ["GITHUB_RUN_ID"]),
        "run_attempt": 1,
        "workflow_revision": os.environ["ADP_WORKFLOW_REVISION"],
        "workflow_path": WORKFLOW,
        "component": "gateway-pricing-recovery",
        "source_revision": source,
        "image": image,
        "original": {"run_id": args.release_run, "attempt": 1, "failed_job_id": failed},
        "original_receipt_sha256": signed[1],
        "allow_partial_refresh": args.allow_partial_refresh,
        "review_reference": args.review_reference,
        "refresh": refresh[0],
        "schedule_enabled": True,
        "log_sha256": hashlib.sha256(log.encode()).hexdigest(),
        "verified_at": time.time(),
    }
    args.proof.write_text(json.dumps(proof, indent=2) + "\n")


if __name__ == "__main__":
    main()
