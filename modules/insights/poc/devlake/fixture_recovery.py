"""Interrupt and restart only protected, pre-approved GitHub fixture jobs."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from provider_profile_source import private_json


REPOSITORY = "aws-e/adp"
SHA = re.compile(r"[0-9a-f]{40}\Z")
RUN_ID = re.compile(r"[1-9][0-9]{0,18}\Z")
POLL_ATTEMPTS = 24
POLL_DEADLINE_SECONDS = 600


def github(method, path):
    if not os.environ.get("GH_TOKEN") or method not in ("GET", "POST") or not path.startswith(f"repos/{REPOSITORY}/actions/runs/"):
        raise ValueError("fixture provider access is unavailable")
    try:
        result = subprocess.run(["gh", "api", "--method", method, "-H", "Accept: application/vnd.github+json", path],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("fixture provider request is unavailable") from error
    if result.returncode or len(result.stdout) > 65536:
        raise ValueError("fixture provider request failed or exceeded limit")
    return result.stdout


def _document(path, api):
    try:
        result = json.loads(api("GET", path))
    except (UnicodeError, json.JSONDecodeError, TypeError) as error:
        raise ValueError("fixture provider response is invalid") from error
    if not isinstance(result, dict):
        raise ValueError("fixture provider response is invalid")
    return result


def _snapshot(fixture, campaign, api, allow_pending=False):
    base = f"repos/{REPOSITORY}/actions/runs/{fixture['run_id']}"
    run = _document(base, api)
    attempt = run.get("run_attempt")
    admitted = (fixture["run_attempt"], fixture["run_attempt"] + 1) if allow_pending else (fixture["run_attempt"],)
    if (run.get("id") != int(fixture["run_id"]) or type(attempt) is not int or attempt not in admitted or
            run.get("head_sha") != fixture["dispatch_revision"] or
            run.get("event") != "workflow_dispatch" or
            run.get("display_title") != fixture.get("display_title", "DevLake fixture " + campaign["fixture_id"]) or
            not isinstance(run.get("repository"), dict) or
            run["repository"].get("id") != int(campaign["repository_id"]) or
            str(run.get("path", "")).split("@", 1)[0] not in (
                fixture["workflow"], f"{REPOSITORY}/{fixture['workflow']}")):
        raise ValueError("fixture run provenance differs from protected pins")
    jobs = _document(base + f"/attempts/{attempt}/jobs?per_page=100", api)
    rows = jobs.get("jobs")
    if not isinstance(rows, list) or jobs.get("total_count") != len(rows):
        raise ValueError("fixture job inventory is incomplete")
    pending = allow_pending and attempt == fixture["run_attempt"] + 1 and run.get("status") in (
        "queued", "requested", "waiting", "pending", "in_progress") and run.get("conclusion") is None
    if pending and not rows:
        return run, None
    matching = [job for job in rows if isinstance(job, dict) and job.get("name") == fixture["job"] and
                job.get("run_id") == int(fixture["run_id"]) and type(job.get("id")) is int]
    if len(matching) != 1:
        raise ValueError("fixture job provenance differs from protected pins")
    job = matching[0]
    if pending and not job.get("runner_name") and job.get("status") in ("queued", "waiting", "pending") and job.get("conclusion") is None:
        return run, None
    if not job.get("runner_name"):
        raise ValueError("fixture job provenance differs from protected pins")
    return run, job


def _save_journal(path, journal):
    descriptor, temporary = tempfile.mkstemp(prefix=".fixture-recovery-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(journal, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def exercise(config, manifest, api=github, wait=time.sleep, clock=time.monotonic, journal_path=None):
    if (not isinstance(config, dict) or not isinstance(manifest, dict) or
            not isinstance(config.get("fixture_id"), str) or not config["fixture_id"] or
            not isinstance(config.get("consent_ref"), str) or not config["consent_ref"] or
            not isinstance(config.get("repository_id"), str) or not RUN_ID.fullmatch(config["repository_id"]) or
            not isinstance(config.get("campaign_run_id"), str) or not RUN_ID.fullmatch(config["campaign_run_id"]) or
            manifest.get("run_id") != config["campaign_run_id"] or
            any(not isinstance(config.get(field), str) or not SHA.fullmatch(config[field]) or
                manifest.get(field) != config[field] for field in ("source_revision", "definition_revision"))):
        raise ValueError("protected fixture consent or campaign pins are unavailable")
    fixtures = config.get("fixtures")
    if not isinstance(fixtures, dict) or set(fixtures) != {"worker", "workflow"}:
        raise ValueError("both independently owned fixture jobs are required")
    for fixture in fixtures.values():
        if (not isinstance(fixture, dict) or not isinstance(fixture.get("run_id"), str) or
                not RUN_ID.fullmatch(fixture["run_id"]) or fixture["run_id"] == config["campaign_run_id"] or
                not isinstance(fixture.get("run_attempt"), int) or type(fixture["run_attempt"]) is not int or
                fixture["run_attempt"] < 1 or
                not isinstance(fixture.get("dispatch_revision"), str) or
                not SHA.fullmatch(fixture["dispatch_revision"]) or
                not isinstance(fixture.get("workflow"), str) or
                not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_-]+\.ya?ml", fixture["workflow"]) or
                fixture["workflow"] == ".github/workflows/devlake-poc-qualify.yml" or
                not isinstance(fixture.get("job"), str) or not fixture["job"] or
                ("display_title" in fixture and (not isinstance(fixture["display_title"], str) or
                 not re.fullmatch(r"ADP deployment orch:[0-9a-f-]{36}", fixture["display_title"])))):
            raise ValueError("fixture run pins are incomplete or include the pilot")
    if len({fixture["workflow"] for fixture in fixtures.values()}) != 2:
        raise ValueError("worker and workflow interruptions must use distinct fixture workflows")
    if len({fixture["run_id"] for fixture in fixtures.values()}) != 2:
        raise ValueError("fixture interruptions must target distinct runs")
    fingerprint = hashlib.sha256(json.dumps({"config": config, "manifest": manifest}, sort_keys=True).encode()).hexdigest()
    if journal_path is not None:
        journal_path = Path(journal_path)
        if not journal_path.is_absolute() or journal_path.is_symlink():
            raise ValueError("fixture journal path must be protected")
        journal = private_json(journal_path) if journal_path.exists() else {
            "fingerprint": fingerprint, "cancel": [], "rerun": []}
        if (set(journal) != {"fingerprint", "cancel", "rerun"} or journal["fingerprint"] != fingerprint or
                any(not isinstance(journal[field], list) or len(journal[field]) != len(set(journal[field])) or
                    not set(journal[field]) <= {"worker", "workflow"} for field in ("cancel", "rerun")) or
                not set(journal["rerun"]) <= set(journal["cancel"])):
            raise ValueError("fixture journal does not match approved attempt")
    else:
        journal = {"fingerprint": fingerprint, "cancel": [], "rerun": []}
    names = ("worker", "workflow")
    for name in names:
        fixture = fixtures[name]
        run, job = _snapshot(fixture, config, api, allow_pending=name in journal["rerun"])
        if name not in journal["cancel"]:
            valid = (run["run_attempt"] == fixture["run_attempt"] and run.get("status") == "in_progress" and
                     run.get("conclusion") is None and job is not None and job.get("status") == "in_progress" and
                     job.get("conclusion") is None)
        elif name not in journal["rerun"]:
            valid = run["run_attempt"] == fixture["run_attempt"] and run.get("conclusion") in (None, "cancelled")
        else:
            valid = (run["run_attempt"] == fixture["run_attempt"] + 1 or
                     run["run_attempt"] == fixture["run_attempt"] and run.get("conclusion") == "cancelled")
        if not valid:
            raise ValueError("fixture restart differs from recorded mutation intent")
    deadline = clock() + POLL_DEADLINE_SECONDS
    for name in names:
        fixture = fixtures[name]
        if name not in journal["cancel"]:
            journal["cancel"].append(name)
            if journal_path is not None:
                _save_journal(journal_path, journal)
            try:
                api("POST", f"repos/{REPOSITORY}/actions/runs/{fixture['run_id']}/cancel")
            except ValueError:
                pass
    for name in names:
        fixture = fixtures[name]
        cancelled = False
        for _ in range(POLL_ATTEMPTS):
            if clock() >= deadline:
                break
            run, job = _snapshot(fixture, config, api, allow_pending=name in journal["rerun"])
            if (run["run_attempt"] == fixture["run_attempt"] and run.get("status") == "completed" and
                    run.get("conclusion") == "cancelled" and job is not None and job.get("conclusion") == "cancelled"):
                cancelled = True
                break
            if name in journal["rerun"] and run["run_attempt"] == fixture["run_attempt"] + 1:
                cancelled = True
                break
            wait(5)
        if not cancelled:
            raise ValueError("fixture interruption was not independently observed")
    for name in names:
        if name not in journal["rerun"]:
            journal["rerun"].append(name)
            if journal_path is not None:
                _save_journal(journal_path, journal)
            try:
                api("POST", f"repos/{REPOSITORY}/actions/runs/{fixtures[name]['run_id']}/rerun")
            except ValueError:
                pass
    observed = {}
    for name in ("worker", "workflow"):
        fixture = fixtures[name]
        for _ in range(POLL_ATTEMPTS):
            if clock() >= deadline:
                break
            run, job = _snapshot(fixture, config, api, allow_pending=True)
            if (run["run_attempt"] == fixture["run_attempt"] + 1 and job is not None and
                    run.get("status") == "completed" and run.get("conclusion") == "success" and
                    job.get("status") == "completed" and job.get("conclusion") == "success"):
                observed[name] = {"run_id": fixture["run_id"], "run_attempt": run["run_attempt"],
                                  "job_id": job["id"], "dispatch_revision": fixture["dispatch_revision"]}
                break
            wait(5)
        if name not in observed:
            raise ValueError("fixture restart was not independently observed")
    return {"scope": "owned-fixture-interruption-and-restart", "campaign_run_id": config["campaign_run_id"],
            "source_revision": config["source_revision"], "definition_revision": config["definition_revision"],
            "consent_sha256": hashlib.sha256(config["consent_ref"].encode()).hexdigest(), "runs": observed}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Interrupt and restart two separately approved fixture runs")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = exercise(private_json(args.config), private_json(args.manifest), journal_path=args.journal)
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
    except (OSError, ValueError, KeyError, TypeError):
        print("FAIL fixture recovery: protected fixture, provider readback or output unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
