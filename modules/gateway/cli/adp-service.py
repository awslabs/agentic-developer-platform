#!/usr/bin/env python3
"""Operate scoped L5 services through the Product gateway."""

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adp_common as common


def parser():
    root = common.Parser(prog="adp service")
    groups = root.add_subparsers(dest="category", required=True, parser_class=common.Parser)

    def command(group, name, *, input_file=False, key=False, match=False, none_match=False, target=None):
        leaf = group.add_parser(name)
        leaf.add_argument("--product", required=True)
        leaf.add_argument("--project", required=True)
        leaf.add_argument("--service", choices=("security", "devops", "finops", "transform", "well_architected"), default="security")
        if target:
            leaf.add_argument("--" + target.replace("_", "-"), required=True)
        if input_file:
            leaf.add_argument("--input", required=True)
        if key:
            leaf.add_argument("--idempotency-key", required=True)
        if match:
            leaf.add_argument("--if-match", required=not none_match)
        if none_match:
            leaf.add_argument("--if-none-match", action="store_true")
        leaf.add_argument("--json", action="store_true")

    for name in ("list", "options", "check"):
        command(groups, name)
    command(groups, "evidence-register", target="request_id")
    command(groups, "evidence-receipt", target="receipt_id")
    config = groups.add_parser("config").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    budget = groups.add_parser("budget").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    command(budget, "show")
    command(budget, "set", input_file=True, match=True, none_match=True)
    for leaf in budget.choices.values():
        leaf.add_argument("--period", choices=("daily", "weekly", "monthly"), required=True)
    command(config, "select-provider", input_file=True)
    for name, opts in (("show", {}), ("history", {}), ("version", {"target": "revision"}),
                       ("update", {"input_file": True, "key": True, "match": True, "none_match": True}),
                       ("refresh", {"input_file": True, "key": True, "match": True})):
        command(config, name, **opts)
    binding = groups.add_parser("binding").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    command(binding, "select-profile", input_file=True)
    for name, opts in (("list", {}), ("show", {"target": "binding_id"}),
                       ("status", {"target": "operation_id"}),
                       ("create", {"input_file": True, "key": True}), ("link", {"input_file": True, "key": True}),
                       *((action, {"input_file": True, "key": True, "match": True}) for action in
                         ("check", "update", "suspend", "resume", "unlink", "cleanup")),
                       ("reconcile", {"target": "operation_id", "input_file": True, "key": True})):
        command(binding, name, **opts)
    for name, opts in (("run", {"key": True}),
                       ("runs", {}), ("status", {"target": "run_id"}),
                       ("results", {}), ("findings", {"target": "result_id"})):
        command(groups, name, **opts)
    groups.choices["results"].add_argument("--run-id", help="Show results for one selected run")
    groups.choices["run"].add_argument("--input", help="Run JSON; omitted uses the saved Continuum branch selection")
    for name in ("runs", "results"):
        leaf = groups.choices[name]
        leaf.add_argument("--limit", type=int, default=25)
        leaf.add_argument("--cursor")
    wait = groups.add_parser("wait")
    wait.add_argument("--product", required=True)
    wait.add_argument("--project", required=True)
    wait.add_argument("--service", choices=("security", "devops", "finops", "transform", "well_architected"), default="security")
    wait.add_argument("--run-id", required=True)
    wait.add_argument("--wait-seconds", type=int, required=True)
    wait.add_argument("--poll-seconds", type=int, default=5)
    wait.add_argument("--json", action="store_true")
    for name in ("cancel", "reconcile", "retry"):
        command(groups, name, target="run_id", input_file=True, key=True)
    result = groups.add_parser("result").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    command(result, "publication", target="result_id")
    command(result, "show", target="result_id")
    command(result, "automatic-remediation", target="result_id")
    command(result, "remediation", target="result_id")
    command(result, "reconcile-findings", target="result_id", input_file=True)
    command(binding, "events", target="binding_id")
    triage = groups.add_parser("triage").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    for action, options in (("set", {"input_file": True, "match": True}), ("history", {})):
        command(triage, action, **options)
        leaf = triage.choices[action]
        leaf.add_argument("--result-id", required=True)
        leaf.add_argument("--finding-id", required=True)
    command(groups, "compare", input_file=True)
    publication = groups.add_parser("publication").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    command(publication, "show", target="publication_id")
    command(publication, "retry", target="publication_id", input_file=True, key=True)
    remediation = groups.add_parser("remediation").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    for name in ("prepare", "start", "verify", "context", "status", "resume", "wait", "merge", "attempts", "retry", "replan", "ci-repair"):
        command(remediation, name, target="result_id", key=name in {"retry", "replan", "ci-repair"})
        leaf = remediation.choices[name]
        leaf.add_argument("--artifact-id", required=True)
        if name not in {"context", "attempts", "retry", "replan", "ci-repair"}:
            leaf.add_argument("--attempt-id", help="Select a linked repair attempt; omitted selects the original repair")
        if name == "replan":
            leaf.add_argument("--input", required=True, help="Owner-authorized scope amendment JSON")
        if name == "ci-repair":
            leaf.add_argument("--expected-head", required=True, help="Current failed CI revision on the existing PR/MR")
        if name in {"retry", "ci-repair"}:
            leaf.add_argument("--expected-task-id", required=True, help="Predecessor Task for the linked attempt")
            leaf.add_argument("--reason", default=("Reproduce and correct the failed repository CI while retaining fixes and required checks."
                                                  if name == "ci-repair" else "Retry repair with the retained findings and scope."))
        if name in {"prepare", "start", "verify"}:
            leaf.add_argument("--input", help="Optional advanced request JSON; saved Product settings are used when omitted")
        if name in {"prepare", "start"}:
            leaf.add_argument("--include-patch", action="append", default=[], help="Include another patch from the same scan")
        if name in {"start", "resume", "wait", "retry", "replan", "ci-repair"}:
            leaf.add_argument("--wait-seconds", type=int, required=name == "wait",
                              help="Watch for up to 3600 seconds; defaults to 3600 with saved settings, 0 with --input")
            leaf.add_argument("--poll-seconds", type=int, default=5)
    continuum = groups.add_parser("continuum").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    command(continuum, "branches")
    continuum.choices["branches"].add_argument("--source-connection-id", required=True)
    continuum.choices["branches"].add_argument("--repository-id", required=True)
    continuum.choices["branches"].add_argument("--page", type=int, default=1)
    continuum.choices["branches"].add_argument("--branch")
    for name in ("prepare", "run"):
        command(continuum, name, input_file=True, key=True)
    prevention = groups.add_parser("prevention").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    command(prevention, "status", target="binding_id")
    command(prevention, "configure", target="binding_id", input_file=True, key=True, match=True)
    artifact = groups.add_parser("artifact").add_subparsers(dest="verb", required=True, parser_class=common.Parser)
    command(artifact, "show", target="artifact_id")
    command(artifact, "download", target="artifact_id")
    artifact.choices["download"].add_argument("--output", required=True)
    for leaf in (groups.choices["check"], groups.choices["run"], config.choices["update"]):
        leaf.add_argument("--observation-effect", help="Prepared original-check challenge for a durable partial request effect")
    return root


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", value):
        raise common.CliError("Use exact Product, Project and resource identifiers.", "usage_error", 1)
    return quote(value, safe="")


def input_json(filename):
    try:
        path = Path(filename)
        if path.stat().st_size > 1024 * 1024:
            raise ValueError("file too large")
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise common.CliError("--input must name a readable JSON object of at most 1 MiB.", "usage_error", 1) from None
    if not isinstance(value, dict):
        raise common.CliError("--input must contain a JSON object.", "usage_error", 1)
    return value


def headers(args):
    result = {}
    key = getattr(args, "idempotency_key", None)
    if key is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
            raise common.CliError("--idempotency-key requires 16–128 letters, digits, _ or -.", "usage_error", 1)
        result["Idempotency-Key"] = key
    match = getattr(args, "if_match", None)
    if getattr(args, "if_none_match", False):
        if match is not None:
            raise common.CliError("Use --if-match or --if-none-match, not both.", "usage_error", 1)
        result["If-None-Match"] = "*"
    elif match is not None:
        if not match.strip():
            raise common.CliError("--if-match requires a nonempty resource ETag.", "usage_error", 1)
        result["If-Match"] = match
    elif hasattr(args, "if_match"):
        raise common.CliError("An update requires --if-match or --if-none-match.", "usage_error", 1)
    return result


def page(args):
    if not 1 <= args.limit <= 100:
        raise common.CliError("--limit must be between 1 and 100.", "usage_error", 2)
    if args.cursor is not None and (not args.cursor or len(args.cursor) > 2048):
        raise common.CliError("--cursor must be a server-issued token of at most 2048 characters.", "usage_error", 2)
    values = {"limit": args.limit}
    if args.cursor is not None:
        values["cursor"] = args.cursor
    return "?" + urlencode(values)


FINOPS_RUN_STATES = {
    "admitted", "materializing", "queued", "submitting", "running", "collecting",
    "succeeded", "partial", "failed", "cancel_requested", "cancelled",
    "outcome_unknown", "expired", "blocked",
}


def transform_verification(args, client, remaining):
    base = ("/v1/products/" + identifier(args.product) + "/projects/" + identifier(args.project)
            + "/services/transform/results")
    cursor = None
    deadline = time.monotonic() + remaining
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        page_path = base + "?" + urlencode({"limit": 100, **({"cursor": cursor} if cursor else {})})
        page = client.request("GET", page_path, timeout=min(remaining, 10))
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise common.CliError("The server returned an invalid result page.", "invalid_response", 5)
        for item in page["items"]:
            if not isinstance(item, dict):
                raise common.CliError("The server returned an invalid result page.", "invalid_response", 5)
            if item.get("run_id") != args.run_id:
                continue
            result_id = item.get("result_id")
            if not isinstance(result_id, str):
                raise common.CliError("The server returned an invalid result reference.", "invalid_response", 5)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            result = client.request("GET", base + "/" + identifier(result_id), timeout=min(remaining, 10))
            if not isinstance(result, dict) or result.get("run_id") != args.run_id or result.get("result_id") != result_id:
                raise common.CliError("The server returned a mismatched result.", "invalid_response", 5)
            return result
        cursor = page.get("next_cursor")
        if cursor is None:
            return None
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 2048:
            raise common.CliError("The server returned an invalid result cursor.", "invalid_response", 5)


def transform_outcome(receipt, result, args):
    scope = result.get("scope")
    run_scope = receipt["scope"]
    if (result.get("service_id") != "transform" or not isinstance(scope, dict)
            or scope.get("product_id") != args.product or scope.get("project_id") != args.project
            or scope.get("tenant_id") != run_scope.get("tenant_id")
            or scope.get("relationship_revision") != run_scope.get("relationship_revision")):
        raise common.CliError("The server returned a mismatched scoped result.", "invalid_response", 5)
    before, after = result.get("tests_before"), result.get("tests_after")
    if (result.get("verification_status") == "succeeded"
            and result.get("scope_status") == "passed"
            and isinstance(before, list) and before and isinstance(after, list) and after
            and all(isinstance(check, dict) and check.get("status") == "passed" for check in before + after)):
        return "ok"
    if result.get("verification_status") in {"partial", "failed"} or any(
            isinstance(check, dict) and check.get("status") == "failed"
            for checks in (before, after) if isinstance(checks, list) for check in checks):
        return "failed"
    return "unknown"


def wait_for_run(args, client, path):
    if not 1 <= args.wait_seconds <= 3600 or not 1 <= args.poll_seconds <= 60:
        raise common.CliError("Wait must be 1–3600 seconds; poll interval must be 1–60 seconds.", "usage_error", 2)
    deadline = time.monotonic() + args.wait_seconds
    receipt = {"run_id": args.run_id}
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return common.envelope("pending", "service wait", receipt, "Read status using the same run ID; do not submit again.")
            receipt = client.request("GET", path, timeout=min(remaining, 10))
            if not isinstance(receipt, dict) or receipt.get("run_id") != args.run_id or not isinstance(receipt.get("state"), str):
                raise common.CliError("The server returned an invalid run receipt.", "invalid_response", 5)
            state = receipt["state"]
            ensure_review_scope(args, receipt)
            if args.service in {"finops", "transform", "well_architected"}:
                scope = receipt.get("scope")
                if (state not in FINOPS_RUN_STATES or not isinstance(scope, dict)
                        or scope.get("product_id") != args.product or scope.get("project_id") != args.project):
                    raise common.CliError("The server returned an invalid scoped run receipt.", "invalid_response", 5)
            if args.service in {"transform", "well_architected"} and (state == "outcome_unknown" or receipt.get("provider_state") == "unknown"):
                response = common.envelope("unknown", "service wait", receipt,
                                           "Read status or reconcile the same run ID; do not submit again.")
                response["error"] = {"code": "run_outcome_unknown", "message": "The run outcome is unknown."}
                return response
            if state == "succeeded":
                if args.service == "transform":
                    result = transform_verification(args, client, max(0, deadline - time.monotonic()))
                    if result is not None:
                        outcome = transform_outcome(receipt, result, args)
                        response = common.envelope(outcome, "service wait", receipt)
                        response["verification"] = result
                        if outcome != "ok":
                            response["error"] = {"code": "verification_" + outcome,
                                                 "message": "Independent patch verification did not pass."}
                        return response
                else:
                    return common.envelope("ok", "service wait", receipt)
            if state in {"partial", "failed", "blocked", "cancelled", "expired"}:
                response = common.envelope("failed", "service wait", receipt)
                response["error"] = {"code": "run_" + state, "message": "The run ended without a complete success."}
                return response
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return common.envelope("pending", "service wait", receipt, "Read status using the same run ID; do not submit again.")
            time.sleep(min(args.poll_seconds, remaining))
    except KeyboardInterrupt:
        return common.envelope("pending", "service wait", receipt,
                               "Watch stopped; hosted work continues. Read status using the same run ID; do not submit again.")


def download_artifact(args, client, path):
    access = client.request("GET", path)
    download_path = path + "/content"
    expected = access.get("artifact", {}).get("sha256") if isinstance(access, dict) else None
    if (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)
            or access.get("download_path") != download_path):
        raise common.CliError("The server returned an invalid artifact reference.", "invalid_response", 5)
    destination = Path(args.output)
    if destination.exists():
        raise common.CliError("Output already exists; choose a new path.", "usage_error", 2)
    request = urllib.request.Request(client.base + download_path,
                                     headers={"Authorization": "Bearer " + common.access_token()}, method="GET")
    try:
        with client.opener.open(request, timeout=30) as response:
            header_digest = response.headers.get("X-Adp-Content-Sha256")
            if response.status != 200 or header_digest != expected:
                raise common.CliError("Artifact checksum metadata is invalid.", "invalid_response", 5)
            checksum = hashlib.sha256()
            size = 0
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as output:
                    while chunk := response.read(65536):
                        size += len(chunk)
                        if size > 64 * 1024 * 1024:
                            raise common.CliError("Artifact exceeds the 64 MiB download limit.", "invalid_response", 5)
                        checksum.update(chunk)
                        output.write(chunk)
                if checksum.hexdigest() != expected:
                    raise common.CliError("Artifact checksum did not match the receipt.", "invalid_response", 5)
            except BaseException:
                destination.unlink(missing_ok=True)
                raise
    except urllib.error.HTTPError as error:
        code = "access_denied" if error.code == 403 else "not_found" if error.code == 404 else "gateway_unavailable"
        raise common.CliError("Artifact download was refused; check access and status.", code,
                              3 if error.code == 403 else 5, status_code=error.code) from None
    except (OSError, urllib.error.URLError, TimeoutError):
        raise common.CliError("Artifact download did not finish; check access and retry.", "gateway_unavailable", 5) from None
    return {"path": str(destination), "sha256": expected, "bytes": size}


def ensure_review_scope(args, payload):
    if args.service != "well_architected":
        return
    if args.category == "config" and args.verb == "select-provider":
        request = input_json(args.input)
        connection = request.get("connection_ref") or {}
        if payload.get("provider_contacted") is not True or payload.get("native_qualified") is not False:
            raise common.CliError("The server returned an invalid provider selection.", "invalid_response", 5)
        for field, kind, selected in (("execution_role_ref", "role", "execution_role_arn"),
                                      ("source_store_ref", "artifact_store", "source_bucket")):
            ref = payload.get(field)
            if (not isinstance(ref, dict)
                    or set(ref) != {"tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"}
                    or any(not isinstance(value, str) or not value for value in ref.values())
                    or ref["project_id"] != args.project or ref["record_type"] != kind
                    or any(ref[key] != connection.get(key) for key in ("tenant_id", "project_id", "source_connection_id"))
                    or ref["record_id"] != request.get(selected) or not re.fullmatch(r"[a-f0-9]{64}", ref["record_revision"])):
                raise common.CliError("The server returned a mismatched Product provider selection.", "invalid_response", 5)
        return
    if args.category == "binding" and args.verb == "select-profile":
        ref = payload.get("native_resource_ref") if isinstance(payload, dict) else None
        request = input_json(args.input)
        if (not isinstance(ref, dict)
                or set(ref) != {"tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"}
                or any(not isinstance(value, str) or not value for value in ref.values())
                or ref["project_id"] != args.project or ref["record_type"] != "agent_profile"
                or ref["record_id"] != request.get("profile_arn") or not re.fullmatch(r"[a-f0-9]{64}", ref["record_revision"])
                or payload.get("configuration_revision") != request.get("configuration_revision")
                or payload.get("provider_contacted") is not True
                or payload.get("state") not in {"ready", "blocked"}
                or not isinstance(payload.get("gaps"), list) or any(not isinstance(gap, str) for gap in payload["gaps"])):
            raise common.CliError("The server returned a mismatched Product profile selection.", "invalid_response", 5)
        return
    is_history = args.category == "config" and args.verb == "history"
    is_collection = args.category in {"runs", "results"} or is_history or (args.category == "binding" and args.verb == "list")
    is_detail = args.category in {"run", "status", "wait", "cancel", "reconcile", "result"} or (
        args.category == "config" and not is_history) or (args.category == "binding" and args.verb == "show")
    if not is_collection and not is_detail:
        return

    def scoped(item):
        scope = item.get("scope") if isinstance(item, dict) else None
        return (isinstance(scope, dict) and isinstance(scope.get("tenant_id"), str) and bool(scope["tenant_id"])
                and scope.get("product_id") == args.product and scope.get("project_id") == args.project)

    if is_collection:
        items = payload.get("items") if isinstance(payload, dict) else None
        valid = isinstance(items, list) and all(scoped(item) for item in items)
    else:
        valid = scoped(payload)
    if not valid:
        raise common.CliError("The server returned a mismatched Product review scope.", "invalid_response", 5)


REMEDIATION_STOP_STATES = {"failed", "partial", "cancelled", "blocked", "expired", "outcome_unknown"}


def remediation_continuation(receipt):
    if "continuation" not in receipt:
        return None
    value = receipt["continuation"]
    try:
        if (not isinstance(value, dict) or value.get("schema") != "continuum-continuation/v1" or value.get("mode") != "server"
                or not isinstance(value.get("operation_id"), str) or not value["operation_id"]
                or value.get("state") not in {"queued", "running", "waiting", "unknown", "blocked", "complete"}
                or value.get("stage") not in {
                    "waiting_task", "waiting_validation", "waiting_publication", "waiting_scan", "waiting_ci", "waiting_merge", "complete"}
                or "reason_code" not in value or value["reason_code"] is not None and not isinstance(value["reason_code"], str)):
            raise ValueError()
        for field in ("updated_at", "expires_at", "retry_at"):
            if field == "retry_at" and value[field] is None:
                continue
            if datetime.fromisoformat(value[field].replace("Z", "+00:00")).tzinfo is None:
                raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise common.CliError("Saved server workflow status is unconfirmed; read remediation status before continuing.",
                              "invalid_response", 5) from None
    return value


def remediation_outcome(receipt):
    if not isinstance(receipt, dict) or not isinstance(receipt.get("state"), str) or not isinstance(receipt.get("fixed"), bool):
        raise common.CliError("The server returned an invalid remediation receipt.", "invalid_response", 5)
    merge = receipt.get("merge") or {}
    continuation = remediation_continuation(receipt)
    if merge.get("state") == "merged":
        return "ok"
    if continuation is not None:
        if continuation["state"] == "blocked":
            return "failed"
        if continuation["state"] != "complete" and datetime.fromisoformat(continuation["expires_at"].replace("Z", "+00:00")) <= datetime.now(UTC):
            return "unknown" if continuation["stage"] in {"waiting_scan", "waiting_merge"} else "failed"
        if continuation["state"] == "unknown":
            return "pending" if continuation["retry_at"] else "unknown"
    if merge.get("state") == "outcome_unknown":
        return "unknown"
    if merge.get("state") == "blocked":
        return "failed"
    if receipt["fixed"] and receipt.get("delivery_mode") != "auto_merge":
        return "ok"
    states = {receipt["state"], (receipt.get("task_observation") or {}).get("state"), receipt.get("candidate_run_state"),
              (receipt.get("rescan_readiness") or {}).get("state")}
    if "outcome_unknown" in states:
        return "unknown"
    if states & (REMEDIATION_STOP_STATES | {"findings_remain", "delivery_limit_exceeded"}):
        return "failed"
    if receipt["state"] == "pr_ready_unverified" and receipt.get("auto_rescan") is not True and receipt.get("delivery_mode") != "auto_merge":
        return "ok"
    return "pending"


def remediation_display(receipt):
    """Keep patch payloads and Task internals out of the ordinary CLI display."""
    outcome = remediation_outcome(receipt)
    merge = receipt.get("merge") or {}
    observation = receipt.get("task_observation") or {}
    merged_progress = "Merged; fix verified in the scanned revision" if receipt["fixed"] else "Merged; security verification pending"
    progress = (merged_progress if merge.get("state") == "merged" else
                "Waiting in the GitHub merge queue" if merge.get("state") == "queued" else
                "Automatic merge needs attention" if merge.get("state") in {"blocked", "outcome_unknown"} else
                "Waiting for GitHub checks before merging" if merge.get("state") in {"pending", "waiting"} else
                "Fix verified by a complete scan" if receipt["fixed"] else
                "Verification scan completed; findings remain" if receipt["state"] == "findings_remain" else
                "Repair Task failed" if observation.get("state") == "failed" else
                "Repair Task cancelled" if observation.get("state") == "cancelled" else
                "Repair or verification needs attention" if outcome in {"failed", "unknown"} else
                "Pull request ready; security verification pending (rescan not selected)" if receipt["state"] == "pr_ready_unverified" else
                "Verification scan in progress" if receipt.get("candidate_run_id") else
                "Checking provider readiness for the verification scan" if receipt["state"] == "rescan_preparing" else
                "Pull request validated; verification scan pending" if receipt.get("publication") else
                "Applying repair, running checks, and opening a pull request" if receipt.get("task_id") else
                "Repair prepared")
    result = {"progress": progress, "fixed": receipt["fixed"]}
    continuation = remediation_continuation(receipt)
    if continuation is not None:
        result["continuation"] = continuation
        if outcome != "ok" and continuation["state"] in {"blocked", "unknown"}:
            result["progress"] = ("Automatic workflow needs attention" if continuation["state"] == "blocked"
                                  else "Automatic workflow outcome needs confirmation")
    if observation.get("state") == "failed" and isinstance(observation.get("error"), dict):
        result["task_error"] = {key: observation["error"][key] for key in ("code", "message") if key in observation["error"]}
    if merge:
        result["merge"] = merge
    publication = receipt.get("publication") or {}
    if publication.get("url"):
        result["pull_request"] = publication["url"]
        result["validation"] = publication.get("validation_status")
    for key in ("attempt_id", "attempt_number", "predecessor_task_id", "task_id", "candidate_run_id",
                "candidate_run_state", "candidate_result_id", "verified_revision"):
        if receipt.get(key):
            result[key] = receipt[key]
    return result


def remediation_recovery(receipt, client=None, path=None, *, timeout=10):
    continuation = remediation_continuation(receipt) if isinstance(receipt, dict) else None
    if continuation is not None:
        if (continuation["state"] in {"queued", "running", "waiting"} or continuation["state"] == "unknown" and continuation["retry_at"]
                ) and datetime.fromisoformat(continuation["expires_at"].replace("Z", "+00:00")) > datetime.now(UTC):
            return "ADP continues the saved workflow after this command exits. Use remediation wait or remediation status to follow progress."
        return "The saved workflow has stopped. Read remediation status and reconcile the retained Task, scan or merge before starting other work."
    if ((receipt or {}).get("task_observation") or {}).get("state") in {"failed", "cancelled"}:
        eligibility = None
        if client is not None and path is not None and timeout > 0 and isinstance(receipt.get("task_id"), str):
            try:
                history = client.request("GET", path + "/attempts", timeout=timeout)
            except common.CliError:
                history = None
            if isinstance(history, dict) and "current_attempt_id" in history and isinstance(history.get("attempts"), list):
                matches = [item for item in history["attempts"] if isinstance(item, dict)
                           and item.get("task_id") == receipt.get("task_id")
                           and "attempt_id" in item
                           and item.get("attempt_id") == receipt.get("attempt_id")]
                if len(matches) == 1:
                    eligibility = matches[0]
                    if history.get("current_attempt_id") != receipt.get("attempt_id"):
                        return "This Task is retained in repair history. Read remediation attempts and continue the current linked attempt."
        if eligibility and eligibility.get("retry_allowed") is True:
            return ("This Task has stopped; remediation resume cannot restart it. Use remediation retry with "
                    "--expected-task-id " + receipt["task_id"] + " and a stable --idempotency-key to create a linked attempt.")
        if eligibility and isinstance(eligibility.get("retry_blocker"), dict):
            message = eligibility["retry_blocker"].get("message")
            if isinstance(message, str) and message:
                return "The stopped Task is retained. " + message
        return ("This Task has stopped; remediation resume cannot restart it. "
                "Read remediation attempts for current retry eligibility and any outstanding cleanup condition.")
    return "Read remediation status or use remediation resume with the same Product, result and patch. The original repair and scan are retained."


class RemediationAttemptClient:
    """Keep an explicit repair selector on every stage, never on ordinary Tasks."""

    STAGES = {"prepare", "status", "verify", "rescan-plan", "rescan-start", "merge"}

    def __init__(self, client, path, attempt_id=None):
        self.client, self.path = client, path
        self.select(attempt_id)

    def select(self, attempt_id):
        if attempt_id is not None and (not isinstance(attempt_id, str) or not re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", attempt_id)):
            raise common.CliError("Repair attempt ID must be a UUID.", "validation_error", 2)
        self.attempt_id = attempt_id

    def __getattr__(self, name):
        return getattr(self.client, name)

    def request(self, method, path, *args, **kwargs):
        selected = self.attempt_id is not None and path in {self.path + "/" + stage for stage in self.STAGES}
        if selected:
            path += "?" + urlencode({"attempt_id": self.attempt_id})
        result = self.client.request(method, path, *args, **kwargs)
        if selected and (not isinstance(result, dict) or result.get("attempt_id") != self.attempt_id):
            raise common.CliError("The response does not identify the selected repair attempt.", "invalid_response", 5)
        return result


def validate_remediation_wait(args, *, required=False):
    if args.wait_seconds is None:
        args.wait_seconds = 0 if getattr(args, "input", None) else 3600
    if not (1 if required else 0) <= args.wait_seconds <= 3600 or not 1 <= args.poll_seconds <= 60:
        raise common.CliError("Wait must be 1–3600 seconds (or 0 for no wait); poll interval must be 1–60 seconds.", "usage_error", 2)


def remediation_request(args, client, path):
    if args.input:
        if args.include_patch:
            raise common.CliError("Use --include-patch with saved Product settings, or select patches in --input.", "usage_error", 2)
        return input_json(args.input)
    context = client.request("GET", path + "/context")
    if (not isinstance(context, dict) or not isinstance(context.get("repository_alias"), str)
            or not isinstance(context.get("acceptance_criteria"), list) or not context["acceptance_criteria"]
            or not all(isinstance(item, str) and item for item in context["acceptance_criteria"])):
        raise common.CliError("Saved Product repair settings are unavailable.", "invalid_response", 5)
    selected = list(dict.fromkeys([args.artifact_id, *args.include_patch]))
    for patch_id in selected:
        identifier(patch_id)
    return {"repository_alias": context["repository_alias"], "acceptance_criteria": context["acceptance_criteria"],
            "review_constraints": context.get("review_constraints", []), "patch_artifact_ids": selected,
            "auto_rescan": context.get("auto_rescan") is True, "delivery_mode": context.get("delivery_mode", "pull_request"),
            "task_board": True}


def wait_for_remediation(args, client, path, *, advance, receipt=None):
    deadline = time.monotonic() + args.wait_seconds
    command = "service remediation " + args.verb
    server_owned = isinstance(receipt, dict) and "continuation" in receipt
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return common.envelope("pending", command, receipt, remediation_recovery(receipt))
            receipt = client.request("GET", path + "/status", timeout=min(remaining, 10))
            if server_owned and "continuation" not in receipt:
                raise common.CliError("Saved server workflow status disappeared; read remediation status before continuing.", "invalid_response", 5)
            server_owned = server_owned or "continuation" in receipt
            outcome = remediation_outcome(receipt)
            if outcome != "pending":
                return common.envelope(outcome, command, receipt, None if outcome == "ok" else
                                       remediation_recovery(receipt, client, path, timeout=max(0, min(deadline - time.monotonic(), 10))))
            if (advance and not server_owned and receipt.get("auto_rescan") is True and receipt["state"] in {"awaiting_rescan", "rescan_preparing"}
                    and not receipt.get("candidate_run_id")):
                receipt = begin_remediation_rescan(client, path)
                server_owned = "continuation" in receipt
                outcome = remediation_outcome(receipt)
                if outcome != "pending":
                    return common.envelope(outcome, command, receipt, None if outcome == "ok" else remediation_recovery(receipt))
            if (advance and not server_owned and receipt.get("delivery_mode") == "auto_merge"
                    and (receipt["fixed"] or receipt["state"] == "pr_ready_unverified")):
                receipt = client.request("POST", path + "/merge", {})
                outcome = remediation_outcome(receipt)
                if outcome != "pending":
                    return common.envelope(outcome, command, receipt, None if outcome == "ok" else remediation_recovery(receipt))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return common.envelope("pending", command, receipt, remediation_recovery(receipt))
            time.sleep(min(args.poll_seconds, remaining))
    except KeyboardInterrupt:
        return common.envelope("pending", command, receipt, "Watch stopped. " + remediation_recovery(receipt))


def begin_remediation_rescan(client, path):
    planned = client.request("POST", path + "/rescan-plan", {})
    if "continuation" in planned:
        remediation_continuation(planned)
        return planned
    receipt = client.request("POST", path + "/rescan-start", {})
    remediation_outcome(receipt)
    readiness = receipt.get("rescan_readiness") or {}
    preparing = (receipt["state"] == "rescan_preparing" and isinstance(readiness, dict)
                 and isinstance(readiness.get("operation_id"), str) and bool(readiness["operation_id"])
                 and readiness.get("state") in {"accepted", "running"})
    if not preparing and (not isinstance(receipt.get("candidate_run_id"), str) or not receipt["candidate_run_id"]):
        raise common.CliError("Verification scan admission was not confirmed. Read the saved status before resuming.", "invalid_response", 5)
    return receipt


def start_remediation(args, client, path, *, saved=None):
    validate_remediation_wait(args)
    if hasattr(client, "last_etag"):
        common.ensure_can_mutate("service.mutate", refresh=True, request=client.request, require_known=True)
    if args.verb in {"resume", "retry"} or getattr(client, "attempt_id", None):
        saved = saved if saved is not None else client.request("GET", path + "/status")
        outcome = remediation_outcome(saved)
        if outcome != "pending":
            return common.envelope(outcome, "service remediation " + args.verb, saved,
                                   None if outcome == "ok" else remediation_recovery(saved, client, path))
        if remediation_continuation(saved) is not None:
            if args.wait_seconds:
                return wait_for_remediation(args, client, path, advance=False, receipt=saved)
            return common.envelope("pending", "service remediation " + args.verb, saved, remediation_recovery(saved))
        body = retained_remediation_request(saved, args.artifact_id)
    else:
        body = remediation_request(args, client, path)
    prepared = client.request("POST", path + "/prepare", body,
                              extra_headers={"Idempotency-Key": f"continuum:{args.result_id}:{args.artifact_id}"})
    if prepared["state"] == "delivery_limit_exceeded":
        return common.envelope("failed", "service remediation " + args.verb, prepared,
                               "Patch review retained. The evidence exceeds the Task artifact limits; "
                               "board repairs reserve one artifact for the plan.")
    if prepared["state"] == "awaiting_artifacts":
        artifact_ids = []
        content = prepared["patch_upload"]["patch"].encode()
        for part in prepared["patch_upload"]["parts"]:
            boundary = "adp-continuum-" + part["content_sha256"]
            content_type = prepared["patch_upload"].get("content_type", "text/plain")
            if content_type not in {"text/plain", "application/json"}:
                raise common.CliError("Unsupported evidence artifact type.", "invalid_response", 5)
            metadata = {"schema_version": "1.0", "content_type": content_type, "content_sha256": part["content_sha256"],
                        "content_length": part["content_length"]}
            multipart = (f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n'.encode()
                + json.dumps(metadata).encode() + f'\r\n--{boundary}\r\n'.encode()
                + f'Content-Disposition: form-data; name="content"; filename="continuum.patch-part"\r\nContent-Type: {content_type}\r\n\r\n'.encode()
                + content[part["offset"]:part["offset"] + part["content_length"]] + f'\r\n--{boundary}--\r\n'.encode())
            uploaded = client.request("POST", "/v1/task-artifacts", multipart,
                                      extra_headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            if uploaded.get("content_sha256") != part["content_sha256"]:
                raise common.CliError("Task artifact digest differs from reviewed patch.", "invalid_response", 5)
            artifact_ids.append(uploaded["artifact_id"])
        prepared = client.request("POST", path + "/prepare", {**body, "artifact_ids": artifact_ids},
                                  extra_headers={"Idempotency-Key": f"continuum:{args.result_id}:{args.artifact_id}"})
    if prepared["state"] == "awaiting_board":
        board = prepared.get("board_upload") or {}
        content = board.get("content", "").encode()
        digest = hashlib.sha256(content).hexdigest()
        if not content or len(content) != board.get("content_length") or digest != board.get("content_sha256"):
            raise common.CliError("Task board differs from the prepared plan.", "invalid_response", 5)
        boundary = "adp-task-board-" + digest
        metadata = {"schema_version": "1.0", "content_type": "application/json", "content_sha256": digest, "content_length": len(content)}
        multipart = (f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n'.encode()
            + json.dumps(metadata).encode() + f'\r\n--{boundary}\r\n'.encode()
            + b'Content-Disposition: form-data; name="content"; filename="task-board.json"\r\nContent-Type: application/json\r\n\r\n'
            + content + f'\r\n--{boundary}--\r\n'.encode())
        uploaded = client.request("POST", "/v1/task-artifacts", multipart,
                                  extra_headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        if uploaded.get("content_sha256") != digest:
            raise common.CliError("Task board upload digest differs.", "invalid_response", 5)
        prepared = client.request("POST", path + "/prepare", {**body, "task_board": True,
                                  "artifact_ids": prepared["task_request"]["artifact_ids"], "board_artifact_id": uploaded["artifact_id"]},
                                  extra_headers={"Idempotency-Key": f"continuum:{args.result_id}:{args.artifact_id}"})
    if prepared["state"] in {"awaiting_artifacts", "awaiting_board", "delivery_limit_exceeded"}:
        raise common.CliError("Task inputs are not fully attached; inspect the retained repair before retrying.", "invalid_response", 5)
    if not prepared.get("task_id"):
        task = client.request("POST", "/v1/tasks", prepared["task_request"], extra_headers={"Idempotency-Key": prepared["idempotency_key"]})
        prepared = client.request("POST", path + "/verify", {"task_id": task["task_id"]})
    outcome = remediation_outcome(prepared)
    if outcome != "pending":
        return common.envelope(outcome, "service remediation " + args.verb, prepared,
                               None if outcome == "ok" else remediation_recovery(prepared, client, path))
    if (remediation_continuation(prepared) is None and prepared.get("auto_rescan") is True
            and prepared["state"] in {"awaiting_rescan", "rescan_preparing"} and not prepared.get("candidate_run_id")):
        prepared = begin_remediation_rescan(client, path)
    if (remediation_continuation(prepared) is None and prepared.get("delivery_mode") == "auto_merge"
            and (prepared["fixed"] or prepared["state"] == "pr_ready_unverified")):
        prepared = client.request("POST", path + "/merge", {})
        outcome = remediation_outcome(prepared)
        if outcome != "pending":
            return common.envelope(outcome, "service remediation " + args.verb, prepared)
    if args.wait_seconds:
        return wait_for_remediation(args, client, path, advance=True, receipt=prepared)
    return common.envelope("accepted", "service remediation " + args.verb, prepared,
                           "Use remediation resume " + ("--attempt-id " + client.attempt_id + " " if getattr(client, "attempt_id", None) else "")
                           + "--wait-seconds 3600 to follow the selected workflow. "
                           "Use remediation status for a read-only refresh.")


def retained_remediation_request(receipt, artifact_id):
    request = receipt.get("task_request") or {}
    body = {"repository_alias": request.get("inputs", {}).get("repository_binding"),
            "acceptance_criteria": request.get("acceptance_criteria"),
            "patch_artifact_ids": receipt.get("patch_artifact_ids", [artifact_id]),
            "review_constraints": receipt.get("review_constraints", []), "auto_rescan": receipt.get("auto_rescan") is True,
            "delivery_mode": receipt.get("delivery_mode", "pull_request")}
    if receipt.get("task_board_enabled") is True:
        body["task_board"] = True
    return body


def prepare_continuum_target(args, client, path, request):
    request_headers = headers(args)
    if hasattr(client, "last_etag"):
        common.ensure_can_mutate("service.mutate", refresh=True, request=client.request, require_known=True)
    prepared = client.request("POST", path + "/continuum/targets", request, extra_headers=request_headers)
    body = prepared.get("input") if isinstance(prepared, dict) else None
    target = prepared.get("target") if isinstance(prepared, dict) else None
    if (not isinstance(body, dict) or not isinstance(target, dict) or body.get("service_id") != "security"
            or body.get("capability") != request.get("capability", "vulnerability_remediation")
            or body.get("configuration_revision") != request["configuration_revision"]
            or body.get("binding_id") != request["binding_id"] or not isinstance(body.get("continuum_target"), dict)
            or body["continuum_target"].get("target_id") != target.get("target_id")
            or body.get("sources") != [target.get("source_ref")]):
        raise common.CliError("Branch preparation was not confirmed. Reuse the original request and idempotency key.", "invalid_response", 5)
    return body


def configured_run(args, client, path):
    body = input_json(args.input) if args.input else None
    if args.service != "security":
        if body is None:
            raise common.CliError("This service requires --input with its run request.", "usage_error", 2)
        return body
    if body is not None and (body.get("capability", "vulnerability_remediation") not in {"vulnerability_remediation", "code_review"}
                             or body.get("continuum_target") is not None or body.get("continuum_verification") is not None):
        return body
    if hasattr(client, "last_etag"):
        common.ensure_can_mutate("service.mutate", refresh=True, request=client.request, require_known=True)
    configuration = client.request("GET", path + "/configuration")
    settings = configuration.get("settings", {}) if isinstance(configuration, dict) else {}
    capability = body.get("capability", "vulnerability_remediation") if body is not None else "vulnerability_remediation"
    selector = settings.get("code_review_branch_selector" if capability == "code_review" else "continuum_branch_selector")
    if not selector:
        if body is None:
            raise common.CliError("Select and save a Continuum repository branch, or provide --input for a fixed-source run.", "usage_error", 2)
        return body
    if body is None:
        triggers = [item for item in settings.get("triggers", []) if item.get("kind") == "manual" and item.get("enabled") is True
                    and item.get("capability") == "vulnerability_remediation"]
        if len(triggers) != 1:
            raise common.CliError(
                "Select one enabled manual Continuum trigger, or provide its configuration_revision and binding_id in --input.", "usage_error", 2)
        body = {"configuration_revision": configuration["revision"], "binding_id": triggers[0]["binding_id"]}
    if (set(body) - {"configuration_revision", "binding_id", "service_id", "capability", "sources"}
            or body.get("service_id", "security") != "security" or body.get("capability", "vulnerability_remediation") != capability
            or type(body.get("configuration_revision")) is not int or body["configuration_revision"] < 1
            or not isinstance(body.get("binding_id"), str) or not body["binding_id"]):
        raise common.CliError("Use the saved Continuum configuration_revision and binding_id for this branch run.", "usage_error", 2)
    if "sources" in body and (not isinstance(body["sources"], list) or len(body["sources"]) != 1
            or not isinstance(body["sources"][0], dict)
            or set(body["sources"][0]) != {"tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"}
            or body["sources"][0].get("record_type") != "repository_commit"
            or not isinstance(body["sources"][0].get("record_revision"), str)
            or not re.fullmatch(r"[a-f0-9]{40}", body["sources"][0]["record_revision"])
            or any(body["sources"][0].get(key) != selector.get(key)
            for key in ("tenant_id", "project_id", "source_connection_id", "record_id"))):
        raise common.CliError("Run source differs from the saved Continuum repository branch.", "usage_error", 2)
    request = {key: body[key] for key in ("configuration_revision", "binding_id")}
    if capability != "vulnerability_remediation":
        request["capability"] = capability
    return prepare_continuum_target(args, client, path, request)


def execute(args, client):
    base = "/v1/products/" + identifier(args.product) + "/projects/" + identifier(args.project)
    path = base + ("/services" if args.category == "list" else "/services/" + args.service)
    method, body = "GET", None
    if args.category == "options":
        path += "/configuration/options"
    elif args.category == "budget":
        if args.service not in {"transform", "well_architected"}:
            raise common.CliError("Native service budgets require --service transform or well_architected.", "usage_error", 2)
        path += "/budget/" + args.period
        if args.verb == "set":
            method, body = "PUT", input_json(args.input)
    elif args.category == "evidence-register":
        if args.service != "security":
            raise common.CliError("Evidence registration requires --service security.", "usage_error", 2)
        path += "/release-evidence/requests/" + identifier(args.request_id) + "/credentials"
        method, body = "POST", {"slot": "cli"}
    elif args.category == "evidence-receipt":
        if args.service != "security":
            raise common.CliError("Evidence receipts require --service security.", "usage_error", 2)
        path += "/release-evidence/edits/" + identifier(args.receipt_id)
    elif args.category == "check":
        path += "/configuration/check"
        method = "POST"
    elif args.category == "config":
        path += "/configuration"
        if args.verb == "select-provider":
            if args.service != "well_architected":
                raise common.CliError("Provider selection requires --service well_architected.", "usage_error", 1)
            path += "/provider-selection"
            method, body = "POST", input_json(args.input)
        elif args.verb == "history":
            path += "/versions"
        elif args.verb == "version":
            if not args.revision.isdecimal() or int(args.revision) < 1:
                raise common.CliError("--revision must be positive.", "usage_error", 1)
            path += "/versions/" + args.revision
        elif args.verb == "update":
            method, body = "PUT", input_json(args.input)
        elif args.verb == "refresh":
            method, body = "POST", input_json(args.input)
            path += "/refresh"
    elif args.category == "continuum":
        if args.service != "security":
            raise common.CliError("Continuum requires --service security.", "usage_error", 2)
        if args.verb == "branches":
            if not 1 <= args.page <= 100 or not re.fullmatch(r"[0-9]+", args.repository_id):
                raise common.CliError("Use a numeric repository ID and page 1–100.", "usage_error", 2)
            query = {"source_connection_id": args.source_connection_id, "repository_id": args.repository_id, "page": args.page}
            if args.branch:
                query["branch"] = args.branch
            path += "/continuum/branches?" + urlencode(query)
        else:
            request = input_json(args.input)
            if (set(request) - {"configuration_revision", "binding_id", "capability"}
                    or request.get("capability", "vulnerability_remediation") not in {"vulnerability_remediation", "code_review"}
                    or type(request.get("configuration_revision")) is not int
                    or request["configuration_revision"] < 1 or not isinstance(request.get("binding_id"), str) or not request["binding_id"]):
                raise common.CliError("Continuum branch run input requires the saved configuration_revision and binding_id.", "usage_error", 2)
            method, body = "POST", request
            if args.verb == "run":
                body = prepare_continuum_target(args, client, path, request)
                path += "/runs"
            else:
                path += "/continuum/targets"
    elif args.category == "remediation":
        if args.service != "security":
            raise common.CliError("Continuum remediation requires --service security.", "usage_error", 2)
        path += "/results/" + identifier(args.result_id) + "/continuum-patches/" + identifier(args.artifact_id)
        client = RemediationAttemptClient(client, path, getattr(args, "attempt_id", None))
        if args.verb == "replan":
            validate_remediation_wait(args)
            body = input_json(args.input)
            if not isinstance(body, dict) or not body.get("expected_predecessor_task_id"):
                raise common.CliError("Replan requires an expected predecessor Task.", "validation_error", 2)
            if hasattr(client, "last_etag"):
                common.ensure_can_mutate("service.mutate", refresh=True, request=client.request, require_known=True)
            saved = client.request("POST", path + "/replan", body, extra_headers=headers(args))
            if (not isinstance(saved, dict) or saved.get("predecessor_task_id") != body["expected_predecessor_task_id"]
                    or saved.get("attempt_kind") != "replan" or not saved.get("scope_amendment_sha256") or not saved.get("attempt_id")):
                raise common.CliError("Linked replan was not confirmed. Reuse the same request and idempotency key.", "invalid_response", 5)
            client.select(saved["attempt_id"])
            return start_remediation(args, client, path, saved=saved)
        if args.verb in {"retry", "ci-repair"}:
            validate_remediation_wait(args)
            if not re.fullmatch(r"tsk_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", args.expected_task_id):
                raise common.CliError("Expected predecessor must be a Task ID.", "validation_error", 2)
            if not 1 <= len(args.reason.strip()) <= 1000:
                raise common.CliError("Retry reason must contain 1–1000 characters.", "validation_error", 2)
            if hasattr(client, "last_etag"):
                common.ensure_can_mutate("service.mutate", refresh=True, request=client.request, require_known=True)
            body = {"expected_predecessor_task_id": args.expected_task_id, "reason": args.reason}
            if args.verb == "ci-repair":
                if not re.fullmatch(r"[a-f0-9]{40}", args.expected_head):
                    raise common.CliError("Expected head must be an immutable commit.", "validation_error", 2)
                body["expected_head_revision"] = args.expected_head
            saved = client.request("POST", path + "/" + args.verb, body, extra_headers=headers(args))
            if args.verb == "ci-repair" and (not isinstance(saved, dict) or saved.get("attempt_kind") != "ci_repair"):
                raise common.CliError("CI repair was not confirmed. Reuse the same request and idempotency key.", "invalid_response", 5)
            if not isinstance(saved, dict) or saved.get("predecessor_task_id") != args.expected_task_id or not saved.get("attempt_id"):
                raise common.CliError("Linked retry was not confirmed. Reuse the same request and idempotency key.", "invalid_response", 5)
            client.select(saved["attempt_id"])
            return start_remediation(args, client, path, saved=saved)
        if args.verb in {"start", "resume"}:
            return start_remediation(args, client, path)
        if args.verb == "wait":
            validate_remediation_wait(args, required=True)
            return wait_for_remediation(args, client, path, advance=False)
        if args.verb == "merge":
            receipt = client.request("POST", path + "/merge", {})
            return common.envelope(remediation_outcome(receipt), "service remediation merge", receipt)
        if args.verb in {"context", "status", "attempts"}:
            path += "/" + args.verb
        else:
            method = "POST"
            if args.verb == "prepare" and client.attempt_id and not args.input:
                body = retained_remediation_request(client.request("GET", path + "/status"), args.artifact_id)
            else:
                body = remediation_request(args, client, path) if args.verb == "prepare" else input_json(args.input) if args.input else {}
            path += "/" + args.verb
    elif args.category == "prevention":
        if args.service != "devops":
            raise common.CliError("Prevention requires --service devops.", "usage_error", 2)
        path += "/bindings/" + identifier(args.binding_id) + "/prevention"
        if args.verb == "configure":
            method, body = "POST", input_json(args.input)
    elif args.category in {"run", "runs", "status", "wait", "cancel", "reconcile", "retry",
                           "results", "result", "findings", "triage", "compare", "publication", "artifact"}:
        if args.service == "finops" and args.category in {"findings", "triage", "compare", "artifact"}:
            raise common.CliError("This operation is unavailable for FinOps.", "unsupported_operation", 5)
        if args.service == "transform" and args.category == "publication":
            raise common.CliError(
                "Transform PR publication is unavailable: no separately authorized SCM handoff. Inspection never publishes.",
                "capability_unavailable", 5,
            )
        if args.service == "transform" and args.category in {"findings", "triage", "compare"}:
            raise common.CliError("This operation is unavailable for Transform.", "unsupported_operation", 5)
        if args.category == "retry" and args.service != "security":
            raise common.CliError("Run retry is unavailable for this service; reconcile the original run.",
                                  "unsupported_operation", 5)
        if args.category == "run":
            method, body = "POST", configured_run(args, client, path)
            path += "/runs"
            if args.service in {"devops", "finops", "transform", "well_architected"} and body.get("service_id") != args.service:
                raise common.CliError("Run input service_id must match --service.", "usage_error", 2)
        elif args.category == "runs":
            path += "/runs" + page(args)
        elif args.category in {"status", "wait", "cancel", "reconcile", "retry"}:
            path += "/runs/" + identifier(args.run_id)
            if args.category == "wait":
                return wait_for_run(args, client, path)
            if args.category in {"cancel", "reconcile", "retry"}:
                path += "/" + args.category
                method, body = "POST", input_json(args.input)
        elif args.category == "results":
            path += "/results" + page(args)
            if args.run_id:
                path += "&run_id=" + identifier(args.run_id)
        elif args.category == "result":
            path += "/results/" + identifier(args.result_id)
            if args.verb == "automatic-remediation":
                if args.service != "security":
                    raise common.CliError("Automatic remediation requires --service security.", "usage_error", 2)
                path += "/automatic-remediation"
            if args.verb == "remediation":
                if args.service != "devops":
                    raise common.CliError("Incident remediation requires --service devops.", "usage_error", 2)
                path += "/devops-remediation"
            if args.verb == "reconcile-findings":
                if args.service != "devops":
                    raise common.CliError("Finding reconciliation requires --service devops.", "usage_error", 2)
                method, body = "POST", input_json(args.input)
                path += "/findings/reconcile"
            if args.verb == "publication":
                detail = client.request("GET", path)
                if not isinstance(detail, dict) or detail.get("result_id") != args.result_id:
                    raise common.CliError("The server returned an invalid result.", "invalid_response", 5)
                ensure_review_scope(args, detail)
                status = client.request("GET", path + "/publication-status")
                if (not isinstance(status, dict) or status.get("result_id") != args.result_id
                        or status.get("revision") != detail.get("revision")
                        or not isinstance(status.get("consumers"), list)):
                    raise common.CliError("The server returned a mismatched publication status.", "invalid_response", 5)
                return common.envelope("ok", "service result publication", status)
        elif args.category == "findings":
            path += "/results/" + identifier(args.result_id) + "/findings"
        elif args.category == "triage":
            path += "/results/" + identifier(args.result_id) + "/findings/" + identifier(args.finding_id) + "/triage"
            if args.verb == "set":
                method, body = "PUT", input_json(args.input)
        elif args.category == "compare":
            path += "/comparisons"
            method, body = "POST", input_json(args.input)
        elif args.category == "publication":
            path += "/publications/" + identifier(args.publication_id)
            if args.verb == "retry":
                path += "/retry"
                method, body = "POST", input_json(args.input)
        elif args.category == "artifact":
            path += "/artifacts/" + identifier(args.artifact_id)
            if args.verb == "download":
                return common.envelope("ok", "service artifact download", download_artifact(args, client, path))
    elif args.category == "binding":
        if args.verb == "select-profile":
            if args.service != "well_architected":
                raise common.CliError("Profile selection requires --service well_architected.", "usage_error", 1)
            path += "/configuration/profile-selection"
            method, body = "POST", input_json(args.input)
        elif args.verb == "events":
            path += "/bindings/" + identifier(args.binding_id) + "/events"
        elif args.verb in ("list", "show"):
            path += "/bindings"
            if args.verb == "show":
                path += "/" + identifier(args.binding_id)
        elif args.verb == "status":
            path += "/binding-operations/" + identifier(args.operation_id)
        elif args.verb == "reconcile":
            path += "/binding-operations/" + identifier(args.operation_id) + "/reconcile"
            method, body = "POST", input_json(args.input)
        else:
            path += "/binding-operations"
            method, body = "POST", input_json(args.input)
            if body.get("action") != args.verb:
                raise common.CliError("Binding input action must match the command.", "usage_error", 1)
    request_headers = headers(args) if method != "GET" else None
    if args.category == "remediation" and args.verb == "prepare":
        request_headers["Idempotency-Key"] = f"continuum:{args.result_id}:{args.artifact_id}"
    effect = getattr(args, "observation_effect", None)
    if effect is not None:
        if re.fullmatch(r"[a-f0-9-]{36}", effect) is None:
            raise common.CliError("--observation-effect must name a prepared challenge.", "usage_error", 1)
        request_headers["X-ADP-Observation-Effect"] = effect
    if (hasattr(client, "last_etag") and method != "GET" and args.category not in {"check", "compare"}
            and not (args.category == "remediation" and args.verb == "start")
            and not (args.category == "binding" and args.verb == "select-profile")
            and not (args.category == "config" and args.verb == "select-provider")):
        common.ensure_can_mutate("service.mutate", refresh=True, request=client.request, require_known=True)
    result = (client.request(method, path, body, extra_headers=request_headers) if method != "GET" else
              client.request(method, path))
    if not isinstance(result, dict):
        raise common.CliError("The server returned an invalid service response.", "invalid_response", 5)
    ensure_review_scope(args, result)
    etag = getattr(client, "last_etag", None)
    if hasattr(client, "last_etag") and (
        args.category == "config" and args.verb not in {"history", "select-provider"}
        or args.category == "binding" and args.verb == "show"
        or args.category == "triage"
    ) and not etag:
        raise common.CliError("The server omitted the required resource ETag.", "invalid_response", 5)
    if args.service in {"transform", "well_architected"} and args.category == "run":
        scope = result.get("scope")
        if (not isinstance(result.get("run_id"), str) or not isinstance(scope, dict)
                or scope.get("product_id") != args.product or scope.get("project_id") != args.project):
            raise common.CliError("The server returned an invalid scoped run receipt.", "invalid_response", 5)
    response = common.envelope("accepted" if args.service in {"transform", "well_architected"} and args.category == "run" else "ok",
                               "service " + args.category + (" " + args.verb if hasattr(args, "verb") else ""), result,
                               "Run accepted, not verified. Use service status or wait to read the original run."
                               if args.service == "well_architected" and args.category == "run" else
                               "Run accepted, not verified. Use service wait for independent checks."
                               if args.service == "transform" and args.category == "run" else None)
    if etag:
        response["etag"] = etag
    if args.category == "remediation" and args.verb == "status" and remediation_outcome(result) == "failed":
        response["next_action"] = remediation_recovery(result, client, client.path)
    return response


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = parser().parse_args(argv)
        response = execute(args, common.Api())
        displayed = response
        if args.category == "remediation" and args.verb != "context" and not args.json and "state" in response["detail"]:
            displayed = {**response, "detail": remediation_display(response["detail"])}
        emitted = common.emit(displayed, args.json)
        if not args.json and response.get("etag"):
            print("ETag:", response["etag"])
        if ((args.category == "wait" or (args.category == "remediation" and args.verb in {"wait", "start", "resume", "merge", "retry"}))
                and response["status"] in {"pending", "failed", "unknown"}):
            return {"pending": 7, "failed": 6, "unknown": 8}[response["status"]]
        return emitted
    except common.CliError as error:
        common.report_error(error, "service", "--json" in argv, include_http_status=True)
        if error.code in {"usage_error", "validation_error"}:
            return 2
        if error.status_code in {409, 412}:
            return 4
        return error.exit_code


if __name__ == "__main__":
    sys.exit(main())
