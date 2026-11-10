#!/usr/bin/env python3
"""Bind Context evaluation to protected Product fixtures; publish no credentials."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import boto3


def validate_report(report, mode, wave):
    """Use this workflow revision's manifest, never a supplied accepted flag."""
    harness = Path(__file__).resolve().parents[1] / "eval/product_context"
    sys.path.insert(0, str(harness))
    from oracles import finalize
    from runner import qualification_manifest, selected_cases

    required = (qualification_manifest() if mode == "qualify" else {
        case["id"]: ["selector_executed", "no_skip_or_failure", "process_succeeded"]
        for case in selected_cases(wave)})
    result = finalize(required, report.get("results", []), report.get("cleanup", {}))
    result["accepted"] = (result["accepted"] and report.get("mode") == mode
                          and report.get("wave") == wave
                          and report.get("required_case_ids") == list(required)
                          and report.get("required_assertions") == required)
    return result, required


def private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("setup", "summarize"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    source = args.source.resolve()
    directory = args.directory.resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("immutable_source_required")
    if args.action == "setup":
        region = os.environ["PRODUCT_CONTEXT_REGION"]
        role = os.environ["PRODUCT_CONTEXT_CHECKS_ROLE"]
        account = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
        if not re.fullmatch(r"arn:aws:iam::" + account + r":role/adp-[a-z0-9-]+-trusted-checks", role):
            raise ValueError("protected_checks_account_mismatch")
        path = source / "tests/e2e/new_ui/product_fixture_bootstrap.py"
        spec = importlib.util.spec_from_file_location("product_fixture_bootstrap", path)
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        fixture = bootstrap.read_configuration(boto3.client("secretsmanager", region_name=region), "dev")
        bootstrap.validate_configuration(fixture, base_url=fixture["base_url"])
        eks = boto3.client("eks", region_name=region)
        cluster_name = os.environ["PRODUCT_CONTEXT_WORKER_CLUSTER"]
        cluster = eks.describe_cluster(name=cluster_name)["cluster"]
        if cluster["arn"].split(":")[4] != account or cluster["status"] != "ACTIVE":
            raise ValueError("context_cluster_binding_mismatch")
        kubeconfig = directory / "kubeconfig"
        subprocess.run(["aws", "eks", "update-kubeconfig", "--name", cluster_name, "--region", region,
                        "--kubeconfig", str(kubeconfig)], check=True, capture_output=True)
        kubeconfig.chmod(0o600)
        subprocess.run(["kubectl", "--kubeconfig", str(kubeconfig), "-n", "agent-context", "get",
                        "scaledjob", "ingestion-worker", "-o", "name"], check=True, capture_output=True)
        config = {
            "base_url": fixture["base_url"], "credentials": fixture["credentials"],
            "expected_identities": {
                "owner": {"user_id": fixture["owner_subject"], "org_id": fixture["tenant_id"]},
                "nonmember": {"user_id": fixture["nonmember_subject"], "org_id": fixture["nonmember_tenant_id"]},
            },
            "cli": str(source / "modules/gateway/cli/adp"),
            "playwright_module": str(directory / "browser/node_modules/playwright"),
            "kubeconfig": str(kubeconfig), "namespace": "agent-context",
            "worker_service_account": "agent-context-sa", "ingestion_timeout_seconds": 600,
        }
        private_json(directory / "target.json", config)
        print("Protected ordinary fixture identities and worker target resolved.")
        return
    mode = os.environ["PRODUCT_CONTEXT_MODE"]
    wave = os.environ["PRODUCT_CONTEXT_WAVE"]
    expected_runs = 2 if mode == "qualify" else 1
    source_harness = source / "modules/agent-context/eval/product_context"
    expected_harness = hashlib.sha256(b"".join(
        path.read_bytes() for path in sorted(source_harness.glob("*")) if path.is_file())).hexdigest()
    reports = []
    for index in range(1, expected_runs + 1):
        report_path = directory / f"run-{index}.json"
        if not report_path.exists():
            continue
        raw = report_path.read_bytes()
        report = json.loads(raw)
        verdict, required = validate_report(report, mode, wave)
        verdict["accepted"] = (verdict["accepted"] and report.get("revisions", {}).get("source") == revision
                               and report.get("revisions", {}).get("harness_sha256") == expected_harness)
        reports.append({
            "report_sha256": hashlib.sha256(raw).hexdigest(), "accepted": verdict["accepted"],
            "counts": verdict["counts"], "cleanup_status": report.get("cleanup", {}).get("status"),
            "harness_sha256": report.get("revisions", {}).get("harness_sha256"),
            "results": [{"case_id": row["case_id"], "status": row["status"] if row.get("status") in
                         {"passed", "failed", "blocked", "skipped", "not_run"} else "failed",
                         "assertions": {key: row.get("assertions", {}).get(key) is True for key in required[row["case_id"]]}}
                        for row in report.get("results", []) if row.get("case_id") in required],
        })
    passed = (len(reports) == expected_runs and all(r["accepted"] and r["cleanup_status"] == "passed" for r in reports))
    public = {"schema_version": 1, "mode": mode, "wave": wave, "accepted": passed,
              "source_revision": revision, "definition_revision": os.environ["GITHUB_WORKFLOW_SHA"],
              "run_id": int(os.environ["GITHUB_RUN_ID"]), "run_attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
              "required_runs": expected_runs, "runs": reports}
    private_json(directory / "public/report.json", public)
    print(json.dumps({"accepted": passed, "observed_runs": len(reports), "required_runs": expected_runs}))
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # AWS exception strings and server responses must not expose private setup.
        print("Context CI setup/report failed: " + type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
