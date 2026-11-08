"""Exercise a consent-pinned native worker stop through the human-owned API."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener

import native_recovery
from provider_profile_source import NoRedirect, private_json


DIGEST = re.compile(r"[0-9a-f]{64}\Z")
ATTEMPTS = 12


def _request(method, url, authorization, body=None):
    headers = {"Authorization": authorization, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        with build_opener(NoRedirect()).open(
                Request(url, data=json.dumps(body).encode() if body is not None else None,
                        headers=headers, method=method), timeout=30) as response:
            if response.status not in (200, 202):
                raise ValueError("native worker operation was refused")
            raw = response.read(65537)
            status = response.status
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise ValueError("native worker operation is unavailable or refused") from error
    if len(raw) > 65536:
        raise ValueError("native worker operation response exceeds limit")
    try:
        result = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("native worker operation response is invalid") from error
    if not isinstance(result, dict):
        raise ValueError("native worker operation response is invalid")
    return status, result


def _save(path, journal):
    descriptor, temporary = tempfile.mkstemp(prefix=".native-worker-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as output:
            os.fchmod(output.fileno(), 0o600)
            json.dump(journal, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def exercise(config, manifest, fixture_config, authorization, journal_path, request=_request, wait=time.sleep):
    operation = native_recovery.preflight(config, manifest, fixture_config)
    if (not isinstance(fixture_config.get("native_worker_consent_ref"), str) or
            not fixture_config["native_worker_consent_ref"] or
            not isinstance(fixture_config.get("fixture_id"), str) or not fixture_config["fixture_id"] or
            not isinstance(fixture_config.get("consent_ref"), str) or not fixture_config["consent_ref"] or
            not isinstance(authorization, str) or not re.fullmatch(r"Bearer [^\s]+", authorization) or
            not isinstance(journal_path, Path) or not journal_path.is_absolute() or
            not journal_path.parent.is_dir()):
        raise ValueError("native worker consent, human session or persistent journal is unavailable")
    gateway = operation["url"].rstrip("/")
    if (urlsplit(gateway).hostname not in operation["allowed_hosts"] or
            not re.fullmatch(r"orch:[0-9a-f-]{36}", operation["invocation_id"])):
        raise ValueError("native worker target is not approved")
    base = gateway + "/api/activity/invocations/" + quote(operation["invocation_id"], safe="")
    operation_id = operation["worker_operation_id"]
    fingerprint = hashlib.sha256(json.dumps({"operation": operation, "manifest": manifest,
                                               "consent": fixture_config["native_worker_consent_ref"]},
                                              sort_keys=True).encode()).hexdigest()
    if journal_path.exists():
        journal = private_json(journal_path)
        if (not isinstance(journal, dict) or journal.get("fingerprint") != fingerprint or
                not isinstance(journal.get("version"), str) or not DIGEST.fullmatch(journal["version"]) or
                journal.get("enroll_intent") is not True or
                journal.get("stop_intent") not in (True, False)):
            raise ValueError("native worker journal differs from protected operation")
    else:
        status, captured = request("GET", base + "/campaign-binding", authorization)
        worker = captured.get("binding", {}).get("execution", {})
        version = captured.get("version")
        if (status != 200 or not isinstance(version, str) or not DIGEST.fullmatch(version) or
                not isinstance(worker, dict) or
                worker.get("invocation_id") != {"S": operation["invocation_id"]} or
                worker.get("flow_id") != {"S": operation["flow_id"]} or
                worker.get("orchestration_node_id") != {"S": operation["node_id"]} or
                worker.get("orchestration_node_attempt") != {"N": str(operation["cycle"])} or
                worker.get("repo") != {"S": "aws-e/adp"} or
                worker.get("source_revision") != {"S": operation["source_revision"]} or
                worker.get("definition_revision") != {"S": operation["definition_revision"]} or
                not isinstance(worker.get("current_credential_epoch"), dict) or
                not worker["current_credential_epoch"].get("N", "").isdecimal() or
                int(worker["current_credential_epoch"]["N"]) < 2 or
                worker.get("status") != {"S": "active"}):
            raise ValueError("native worker is not the renewed, active owned fixture")
        journal = {"fingerprint": fingerprint, "version": version, "enroll_intent": True, "stop_intent": False}
        _save(journal_path, journal)
    body = {"expected_version": journal["version"]}
    if not journal["stop_intent"]:
        status, receipt = request("PUT", base + "/campaign-enrollment/" + operation_id, authorization, body)
        if (status != 200 or receipt.get("version") != journal["version"] or
                receipt.get("operation_id") != operation_id or receipt.get("status") != "prepared"):
            raise ValueError("native worker enrollment did not match the journal")
        journal["stop_intent"] = True
        _save(journal_path, journal)
    for _ in range(ATTEMPTS):
        status, receipt = request("POST", base + "/campaign-stop/" + operation_id, authorization, body)
        if (status == 200 and receipt.get("operation_id") == operation_id and
                receipt.get("expected_version") == journal["version"] and
                receipt.get("status") == "workload_exited"):
            return {"scope": "human-owned-native-worker-exit-request", "operation_sha256": hashlib.sha256(operation_id.encode()).hexdigest(),
                    "exit_sha256": hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()}
        if status != 202 or receipt.get("operation_id") != operation_id or receipt.get("status") != "stop_requested":
            raise ValueError("native worker stop is unobserved or changed")
        wait(5)
    raise ValueError("native worker exit was not observed within bounded polling")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Stop an approved native fixture with its human owner's session")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--fixture-config", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        exercise(private_json(args.config), private_json(args.manifest), private_json(args.fixture_config),
                 os.environ.get("ADP_DEVLAKE_FIXTURE_HUMAN_AUTHORIZATION"), args.journal)
    except (OSError, ValueError, KeyError, TypeError):
        print("FAIL native worker: owned consent, binding or observed exit is unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
