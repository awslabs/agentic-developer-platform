"""Independently read the native flow and checkpoint without forging acceptance predicates.

The usage-read routes intentionally withhold execution authority bindings. This
measurement is not the privileged native attestation required by the pilot.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener

import authority_readback
import criterion_producers
import native_recovery
import recovery_scenario
import resume_campaign
import source_reader
from provider_profile_source import NoRedirect, private_json
from verify_campaign import _pilot_pins


DIGEST = re.compile(r"[0-9a-f]{64}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
MAX_RESPONSE = 1024 * 1024
MAX_FLOW_EXECUTIONS = 1000
MAX_ACTIONS_PER_EXECUTION = 20
MAX_WORKFLOW_JOBS = 1000


class ProjectionPending(ValueError):
    pass


def gateway_read(url, authorization, allowed_hosts):
    parsed = urlsplit(url) if isinstance(url, str) else None
    if (parsed is None or parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment or
            parsed.hostname not in allowed_hosts or parsed.port not in (None, 443) or not parsed.path or
            not isinstance(authorization, str) or not authorization.startswith("Bearer ") or
            not authorization.split(" ", 1)[1]):
        raise ValueError("native read requires an approved HTTPS endpoint and bearer access")
    try:
        with build_opener(NoRedirect()).open(
                Request(url, headers={"Authorization": authorization, "Accept": "application/json"}),
                timeout=30) as response:
            if response.status != 200:
                raise ValueError("native gateway read did not succeed")
            raw = response.read(MAX_RESPONSE + 1)
    except HTTPError as error:
        if (error.code == 409 and
                re.fullmatch(r"(?:/api)?/engineering-insights/v1/projects/[A-Za-z0-9_-]+/results", parsed.path)):
            try:
                pending = error.read(MAX_RESPONSE + 1)
                if len(pending) <= MAX_RESPONSE and json.loads(pending) == {
                        "error": {"code": "projection_pending", "message": "Result unavailable"}}:
                    raise ProjectionPending("selected result projection is pending") from error
            except (UnicodeError, json.JSONDecodeError):
                pass
        raise ValueError("native gateway read is unavailable") from error
    except (URLError, TimeoutError, OSError) as error:
        raise ValueError("native gateway read is unavailable") from error
    if len(raw) > MAX_RESPONSE:
        raise ValueError("native gateway read is too large")
    try:
        document = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("native gateway response is invalid") from error
    if not isinstance(document, (list, dict)):
        raise ValueError("native gateway response is invalid")
    return document, hashlib.sha256(raw).hexdigest()


def github_read(path, request=source_reader._github):
    raw = request(path)
    if not isinstance(raw, bytes) or len(raw) > source_reader.MAX_ARCHIVE_BYTES:
        raise ValueError("native workflow source is unavailable")
    try:
        document = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("native workflow source is invalid") from error
    if not isinstance(document, dict):
        raise ValueError("native workflow source is invalid")
    return document, hashlib.sha256(raw).hexdigest()


def workflow_observation(pins, request=github_read):
    base = f"repos/{source_reader.REPOSITORY}/actions/runs/{pins['run_id']}"
    run, run_digest = request(base)
    jobs_url = base + f"/attempts/{pins['run_attempt']}/jobs?per_page=100"
    jobs = []
    pages = []
    total = None
    while total is None or len(jobs) < total:
        path = jobs_url + (f"&page={len(pages) + 1}" if pages else "")
        page, digest = request(path)
        listing = page.get("jobs") if isinstance(page, dict) else None
        if (not isinstance(listing, list) or type(page.get("total_count")) is not int or
                not 0 <= page["total_count"] <= MAX_WORKFLOW_JOBS or
                (total is not None and page["total_count"] != total) or
                len(listing) != min(100, page["total_count"] - len(jobs)) or
                not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
            raise ValueError("native workflow run, attempt or job inventory differs")
        total = page["total_count"]
        jobs.extend(listing)
        pages.append((path, listing, digest))
    if len(pages) > 1:
        for path, original, digest in pages:
            confirmation, repeated_digest = request(path)
            if (not isinstance(confirmation, dict) or confirmation.get("total_count") != total or
                    confirmation.get("jobs") != original or repeated_digest != digest):
                raise ValueError("native workflow job inventory changed during readback")
    if (run.get("id") != int(pins["run_id"]) or run.get("run_attempt") != int(pins["run_attempt"]) or
            run.get("head_sha") != pins["dispatch_revision"] or run.get("event") != "workflow_dispatch" or
            str(run.get("path", "")).split("@", 1)[0] not in
            (".github/workflows/devlake-poc-qualify.yml",
             f"{source_reader.REPOSITORY}/.github/workflows/devlake-poc-qualify.yml") or
            run.get("conclusion") not in (None, "success") or
            any(not isinstance(job, dict) or type(job.get("id")) is not int or job["id"] < 1 or
                job.get("run_id") != run["id"] or not isinstance(job.get("name"), str)
                for job in jobs) or
            len({job["id"] for job in jobs}) != len(jobs)):
        raise ValueError("native workflow run, attempt or job inventory differs")
    names = [job["name"] for job in jobs]
    if (len(set(names)) != len(names) or
            any(not any(job["name"] == f"window-{window:02} / observe" and
                        job.get("conclusion") == "success" for job in jobs) for window in range(12))):
        raise ValueError("native workflow has missing or failed observation windows")
    jobs_digest = (pages[0][2] if len(pages) == 1 else
                   hashlib.sha256(json.dumps([page[2] for page in pages],
                                             separators=(",", ":")).encode()).hexdigest())
    return {"run_sha256": run_digest, "attempt_jobs_sha256": jobs_digest, "window_count": 12}


def dispatch_observation(config, actions, request=github_read):
    selection = config.get("provider_dispatch")
    if not actions:
        return {"matched_count": 0, "verified_count": 0}, set()
    if (not isinstance(selection, dict) or
            type(selection.get("repository_id")) is not int or selection["repository_id"] < 1 or
            not isinstance(selection.get("dispatch_revision"), str) or
            not SHA.fullmatch(selection["dispatch_revision"]) or
            not isinstance(selection.get("source_revision"), str) or
            not SHA.fullmatch(selection["source_revision"]) or
            not isinstance(selection.get("workflow"), str) or
            not re.fullmatch(r"\.github/workflows/[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", selection["workflow"]) or
            not isinstance(selection.get("branch"), str) or not selection["branch"]):
        raise ValueError("selected provider dispatch readback is missing")
    try:
        started = datetime.fromisoformat(selection["window_started_at"])
        ended = datetime.fromisoformat(selection["window_ended_at"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("provider dispatch readback has no bounded window") from error
    if (started.tzinfo is None or ended.tzinfo is None or
            not 0 < (ended - started).total_seconds() <= 7 * 86400):
        raise ValueError("provider dispatch readback has no bounded window")
    url = (f"repos/{source_reader.REPOSITORY}/actions/workflows/" +
           quote(selection["workflow"].rsplit("/", 1)[1], safe="") + "/runs?event=workflow_dispatch&per_page=100" +
           "&created=" + quote(started.isoformat() + ".." + ended.isoformat(), safe=""))
    runs = []
    digests = []
    total = None
    while total is None or len(runs) < total:
        page, digest = request(url + f"&page={len(runs) // 100 + 1}")
        listing = page.get("workflow_runs") if isinstance(page, dict) else None
        if (not isinstance(listing, list) or type(page.get("total_count")) is not int or
                not 0 <= page["total_count"] <= 1000 or
                (total is not None and page["total_count"] != total) or
                len(listing) != min(100, page["total_count"] - len(runs)) or
                not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
            raise ValueError("provider dispatch run listing is incomplete")
        total = page["total_count"]
        runs.extend(listing)
        digests.append(digest)
    if len(runs) > 100:
        for index, digest in enumerate(digests):
            page, repeated_digest = request(url + f"&page={index + 1}")
            if (not isinstance(page, dict) or page.get("total_count") != total or
                    page.get("workflow_runs") != runs[index * 100:(index + 1) * 100] or
                    repeated_digest != digest):
                raise ValueError("provider dispatch run listing changed during readback")
    if (any(not isinstance(run, dict) or type(run.get("id")) is not int or run["id"] < 1
            for run in runs) or len({run["id"] for run in runs}) != total):
        raise ValueError("provider dispatch run listing repeats a run")
    matches = []
    verified_actions = set()
    for _, _, _, action in actions:
        key = re.fullmatch(r"delivery-dispatch:([0-9a-f]{40}):(initial|rerun:([1-9][0-9]*):([1-9][0-9]*))",
                           action["operation_key"])
        digest = action.get("dispatch_correlation_sha256")
        if (key is None or key[1] != selection["source_revision"] or
                not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
            raise ValueError("native dispatch action has no bound provider correlation")
        try:
            prepared_at = datetime.fromisoformat(action["created_at"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("native dispatch action has no bounded creation time") from error
        if prepared_at.tzinfo is None or not started <= prepared_at <= ended:
            raise ValueError("native dispatch action has no bounded creation time")
        matched = [run for run in runs if isinstance(run, dict) and
                   isinstance(run.get("display_title"), str) and
                   run["display_title"].startswith("ADP deployment ") and
                   hashlib.sha256(run["display_title"].removeprefix("ADP deployment ").encode()).hexdigest() == digest]
        if len(matched) > 1:
            raise ValueError("provider dispatch correlation is ambiguous")
        if matched:
            run = matched[0]
            path = str(run.get("path", "")).split("@", 1)[0].removeprefix(source_reader.REPOSITORY + "/")
            try:
                created_at = datetime.fromisoformat(run["created_at"])
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError("provider dispatch run has no bounded creation time") from error
            if (path != selection["workflow"] or run.get("head_sha") != selection["dispatch_revision"] or
                    run.get("head_branch") != selection["branch"] or run.get("event") != "workflow_dispatch" or
                    not isinstance(run.get("repository"), dict) or
                    run["repository"].get("id") != selection["repository_id"] or
                    type(run.get("id")) is not int or run["id"] < 1 or
                    type(run.get("run_attempt")) is not int or run["run_attempt"] < 1 or
                    (key[4] is not None and run["run_attempt"] != int(key[4]) + 1) or
                    (key[3] is not None and run["id"] != int(key[3])) or
                    run.get("status") not in ("queued", "in_progress", "completed") or
                    (run["status"] == "completed") != (run.get("conclusion") is not None) or
                    created_at.tzinfo is None or not started <= created_at <= ended or
                    (key[4] is None and created_at < prepared_at) or
                    (action.get("receipt_ref") is not None and
                     action["receipt_ref"] not in ("github/actions/runs/" + str(run["id"]),))):
                raise ValueError("provider dispatch run differs from native action and selected release")
            matches.append((action["id"], run["id"], run["run_attempt"], run.get("conclusion")))
            if action["status"] == "succeeded" and run["status"] == "completed" and run["conclusion"] == "success":
                verified_actions.add(action["id"])
    if len({(run_id, attempt) for _, run_id, attempt, _ in matches}) != len(matches):
        raise ValueError("provider dispatch run was reused across native actions")
    return ({"matched_count": len(matches), "verified_count": len(verified_actions),
             "runs_sha256": hashlib.sha256(json.dumps(digests, separators=(",", ":")).encode()).hexdigest(),
             "matches_sha256": hashlib.sha256(json.dumps(matches, separators=(",", ":")).encode()).hexdigest()},
            verified_actions)


def flow_observation(config, read=gateway_read, provider=dispatch_observation):
    required = ("url", "authorization", "allowed_hosts", "flow_id", "node_id", "node_cycle",
                "node_attempts", "plan_version", "plan_hash", "decision_id",
                "window_started_at", "window_ended_at")
    if (not isinstance(config, dict) or any(not config.get(field) for field in required) or
            not isinstance(config["url"], str) or
            urlsplit(config["url"]).scheme != "https" or
            config["url"] != "https://" + urlsplit(config["url"]).netloc or
            not isinstance(config["allowed_hosts"], list) or not config["allowed_hosts"] or
            type(config["plan_version"]) is not int or config["plan_version"] < 1 or
            type(config["node_cycle"]) is not int or config["node_cycle"] < 1 or
            type(config["node_attempts"]) is not int or config["node_attempts"] < 1 or
            not isinstance(config["plan_hash"], str) or not DIGEST.fullmatch(config["plan_hash"]) or
            not isinstance(config["decision_id"], str) or len(config["decision_id"]) > 128 or
            any(not isinstance(config[field], str) or not re.fullmatch(r"[0-9a-f-]{36}", config[field])
                for field in ("flow_id", "node_id"))):
        raise ValueError("selected native flow and accepted plan pins are required")
    base = config["url"].rstrip("/") + "/api/orchestration/flows/" + quote(config["flow_id"], safe="")
    def fetch(path):
        return read(base + path, config["authorization"], config["allowed_hosts"])
    plans, plans_digest = fetch("/plans")
    pages = []
    total = None
    offset = 0
    while total is None or offset < total:
        execution, page_digest = fetch(f"/execution?limit=200&offset={offset}")
        rows = execution.get("executions") if isinstance(execution, dict) else None
        if (not isinstance(rows, list) or execution.get("legacy") is not False or
                execution.get("flow_id") != config["flow_id"] or
                type(execution.get("total")) is not int or
                not 0 < execution["total"] <= MAX_FLOW_EXECUTIONS or
                type(execution.get("offset")) is not int or execution["offset"] != offset or
                execution.get("limit") not in (None, 200) or
                (total is not None and execution["total"] != total) or
                len(rows) != min(200, execution["total"] - offset) or
                any(not isinstance(row, dict) or not isinstance(row.get("id"), str) or
                    not row["id"] or not isinstance(row.get("node_id"), str) or
                    not row["node_id"] or type(row.get("cycle")) is not int or row["cycle"] < 1 or
                    row.get("action_overflow") is not False or
                    not isinstance(row.get("actions"), list) for row in rows)):
            raise ValueError("native execution ledger is missing or truncated")
        total = execution["total"]
        pages.append((offset, rows, page_digest))
        offset += len(rows)
    rows = [row for _, page, _ in pages for row in page]
    if len({row["id"] for row in rows}) != total:
        raise ValueError("native execution ledger repeats an execution")
    actions = []
    for row in rows:
        if len(row["actions"]) > MAX_ACTIONS_PER_EXECUTION:
            raise ValueError("native action inventory exceeds the complete readback bound")
        for action in row["actions"]:
            if (not isinstance(action, dict) or not isinstance(action.get("id"), str) or
                    not action["id"] or not isinstance(action.get("operation_key"), str) or
                    not action["operation_key"] or
                    action.get("status") not in ("prepared", "dispatched", "succeeded", "failed", "unknown") or
                    type(action.get("attempt")) is not int or action["attempt"] < 0 or
                    type(action.get("resolved")) is not bool or
                    action["resolved"] != (action["status"] in ("succeeded", "failed")) or
                    (action.get("receipt_ref") is not None and
                     (not isinstance(action["receipt_ref"], str) or not action["receipt_ref"]))):
                raise ValueError("native action inventory is incomplete or inconsistent")
            actions.append((row["id"], row.get("node_id"), row.get("cycle"), action))
    if (len({action[3]["id"] for action in actions}) != len(actions) or
            len({(action[0], action[3]["operation_key"]) for action in actions}) != len(actions)):
        raise ValueError("native action inventory repeats an action")
    if len(pages) > 1:
        for offset, original, _ in pages:
            confirmation, _ = fetch(f"/execution?limit=200&offset={offset}")
            if (not isinstance(confirmation, dict) or confirmation.get("flow_id") != config["flow_id"] or
                    confirmation.get("legacy") is not False or confirmation.get("total") != total or
                    confirmation.get("offset") != offset or confirmation.get("executions") != original):
                raise ValueError("native execution ledger changed during readback")
    execution_digest = (pages[0][2] if len(pages) == 1 else
                        hashlib.sha256(json.dumps([page[2] for page in pages],
                                                  separators=(",", ":")).encode()).hexdigest())
    recovery, recovery_digest = read(
        config["url"].rstrip("/") + "/api/orchestration/nodes/" + quote(config["node_id"], safe="") +
        "/recovery?flow_id=" + quote(config["flow_id"], safe=""),
        config["authorization"], config["allowed_hosts"])
    if not isinstance(plans, list) or len(plans) != len({plan.get("version") for plan in plans if isinstance(plan, dict)}):
        raise ValueError("native accepted plan inventory is missing or ambiguous")
    selected = [plan for plan in plans if isinstance(plan, dict) and
                plan.get("version") == config["plan_version"] and plan.get("plan_hash") == config["plan_hash"] and
                plan.get("accepted_by_decision_id") == config["decision_id"] and
                plan.get("superseded_at") is None]
    if len(selected) != 1:
        raise ValueError("native accepted plan version or authority reference differs")
    plan_document = selected[0].get("plan_document")
    if not isinstance(plan_document, dict) or not plan_document:
        raise ValueError("native accepted plan document is missing")
    mapping_selection = config.get("acceptance_mapping")
    mapping_digest = None
    if mapping_selection is not None:
        if (plan_document.get("intent_ref") != "8887" or
                plan_document.get("acceptance_mapping") != mapping_selection):
            raise ValueError("native accepted plan acceptance mapping differs")
        mapping_digest = hashlib.sha256(json.dumps(
            mapping_selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    requirement_digest = (criterion_producers.accepted_requirement_revisions(
        plan_document, config["requirements"]) if "requirements" in config else None)
    document_digest = hashlib.sha256(json.dumps(
        plan_document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    relevant = [row for row in rows if isinstance(row, dict) and row.get("node_id") == config["node_id"] and row.get("cycle") == config["node_cycle"]]
    if (len(relevant) != 1 or relevant[0].get("action_overflow") is not False or
            not isinstance(relevant[0].get("actions"), list) or
            not isinstance(recovery, dict) or recovery.get("contract") != "node-recovery-v1" or
            recovery.get("flow_id") != config["flow_id"] or recovery.get("node_id") != config["node_id"] or
            recovery.get("attempts") != config["node_attempts"] or
            not isinstance(recovery.get("revision"), str) or not DIGEST.fullmatch(recovery["revision"])):
        raise ValueError("native recovery snapshot differs from complete execution")
    dispatches = [entry for entry in actions if entry[3].get("kind") == "delivery_workflow_dispatch"]
    provider_result, verified_actions = provider(config, dispatches)
    all_unresolved = [(execution_id, node_id, cycle, action["id"], action["operation_key"],
                       action["attempt"], action["status"], action.get("receipt_ref"))
                      for execution_id, node_id, cycle, action in actions
                      if action["id"] not in verified_actions and
                      (action["status"] != "succeeded" or not action.get("receipt_ref") or
                       action["receipt_ref"].startswith(("workflow-dispatch/", "github/actions/runs/")) or
                       action.get("kind") == "delivery_workflow_dispatch")]
    unresolved = [entry for entry in all_unresolved if entry[0] == relevant[0]["id"]]
    unverified_successes = [(execution_id, node_id, cycle, action["id"], action["operation_key"],
                             action["attempt"], action.get("receipt_ref"))
                            for execution_id, node_id, cycle, action in actions
                            if action["status"] == "succeeded" and action["id"] not in verified_actions]
    interventions = criterion_producers.human_decisions(config, read)
    confirmed_plans, confirmed_digest = fetch("/plans")
    if confirmed_plans != plans or confirmed_digest != plans_digest:
        raise ValueError("native accepted plan changed during readback")
    return {"plans_sha256": plans_digest, "accepted_plan_document_sha256": document_digest,
            "accepted_requirements_sha256": requirement_digest,
            "accepted_mapping_sha256": mapping_digest,
            "execution_sha256": execution_digest,
            "recovery_sha256": recovery_digest, "plan_hash": config["plan_hash"],
            "decision_id_sha256": hashlib.sha256(config["decision_id"].encode()).hexdigest(),
            "recovery_revision_sha256": hashlib.sha256(recovery["revision"].encode()).hexdigest(),
            "observed_action_count": len(relevant[0]["actions"]), "unresolved_action_count": len(unresolved),
            "flow_unresolved_action_count": len(all_unresolved),
            "flow_unresolved_actions_sha256": hashlib.sha256(
                json.dumps(all_unresolved, separators=(",", ":")).encode()).hexdigest(),
            "flow_unverified_success_count": len(unverified_successes),
            "flow_unverified_successes_sha256": hashlib.sha256(
                json.dumps(unverified_successes, separators=(",", ":")).encode()).hexdigest(),
            "human_decisions": interventions, "provider_dispatch": provider_result}


def checkpoint_observation(root, manifest_path, revision):
    campaign_id = resume_campaign.campaign_from_manifest(root, manifest_path, revision)
    result = resume_campaign.qualify_unattended(root, campaign_id, revision)
    if result != {"scope": "offline-evidence-evaluation", "status": "pass", "scenario": "AC-02-c3"}:
        raise ValueError("native checkpoint continuation is incomplete")
    directory, frozen, limits, _ = resume_campaign.admitted(root, campaign_id, revision,
                                                              resume_campaign._clock())
    checkpoint = resume_campaign._read_private(directory / "checkpoint.json", "checkpoint")
    report = resume_campaign._read_private(directory / "report.json", "report")
    if (checkpoint.get("frozen_sha256") != resume_campaign.campaign._digest(frozen) or
            checkpoint.get("limits_sha256") != resume_campaign.campaign._digest(limits) or
            report.get("sample_sha256") != checkpoint["frozen_sha256"] or
            report.get("batch_count") != len(checkpoint["batches"])):
        raise ValueError("native checkpoint sample or limits differ from approved launch")
    freshness = resume_campaign.campaign.verify_campaign.freshness(
        frozen["updates"], checkpoint["reads"], limits["limits"])
    bounds = resume_campaign.campaign.verify_campaign.operating_bounds(checkpoint, limits)
    if report.get("freshness") != freshness or report.get("bounds") != bounds:
        raise ValueError("native checkpoint freshness or bounds differ from original observations")
    continuation = checkpoint.get("continuation")
    if not isinstance(continuation, dict) or not continuation:
        raise ValueError("native continuation operation is missing")
    operation_id = next(iter(continuation.values()))["data"]["operation_id"]
    return {"scope": "offline-checkpoint-correlated-with-native-readbacks",
            "operation_id_sha256": hashlib.sha256(operation_id.encode()).hexdigest(),
            "checkpoint_sha256": hashlib.sha256(json.dumps(checkpoint, sort_keys=True).encode()).hexdigest(),
            "report_sha256": hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest(),
            "window_count": len(checkpoint["batches"]), "continuation": result,
            "freshness": {"status": freshness["status"], "expected": freshness["expected"],
                          "matched": freshness["matched"], "p95_minutes": freshness["p95_minutes"],
                          "span_hours": freshness["span_hours"],
                          "sha256": resume_campaign.campaign._digest(freshness)},
            "bounds": {"status": bounds["status"], "sha256": resume_campaign.campaign._digest(bounds)}}


def collect(manifest, config, root, manifest_path, workflow=workflow_observation,
            flow=flow_observation, checkpoint=checkpoint_observation, authority=authority_readback.observe,
            repair=native_recovery.observe, requirements=criterion_producers.requirements_snapshot,
            mapping=criterion_producers.acceptance_inventory_snapshot):
    pins = _pilot_pins(manifest)
    if (not isinstance(config, dict) or config.get("source_revision") != pins["source_revision"] or
            config.get("definition_revision") != pins["definition_revision"] or
            not isinstance(config.get("dispatch_revision"), str) or
            not SHA.fullmatch(config["dispatch_revision"])):
        raise ValueError("native source revision pins differ")
    accepted_requirements = manifest.get("requirements")
    if (not isinstance(accepted_requirements, list) or not accepted_requirements or
            config.get("requirements") != accepted_requirements):
        raise ValueError("protected requirements selection differs from campaign manifest")
    mapping_digest = manifest.get("acceptance_mapping_sha256")
    if (not isinstance(mapping_digest, str) or not DIGEST.fullmatch(mapping_digest) or
            config.get("acceptance_mapping_sha256") != mapping_digest):
        raise ValueError("protected acceptance mapping differs from campaign manifest")
    mapping_selection = {"source_revision": pins["source_revision"], "mapping_sha256": mapping_digest}
    launch = manifest.get("launch")
    gateway = config.get("gateway")
    if (not isinstance(launch, dict) or not isinstance(gateway, dict) or
            gateway.get("window_started_at") != launch.get("planned_start_at") or
            gateway.get("window_ended_at") != launch.get("workflow_until") or
            not launch.get("planned_start_at") or not launch.get("workflow_until")):
        raise ValueError("protected human-decision window differs from campaign manifest")
    observed_mapping = mapping(pins["source_revision"], mapping_digest, accepted_requirements,
                               mapping_selection, launch["planned_start_at"])
    if (not isinstance(observed_mapping, dict) or
            observed_mapping.get("scope") != "pinned-acceptance-mapping-readback" or
            observed_mapping.get("source_revision") != pins["source_revision"] or
            observed_mapping.get("mapping_sha256") != mapping_digest or
            observed_mapping.get("criterion_count") != 49 or
            observed_mapping.get("pilot_criterion_count") != 46 or
            observed_mapping.get("selector_count") != 39 or
            not isinstance(observed_mapping.get("selectors_sha256"), str) or
            not DIGEST.fullmatch(observed_mapping["selectors_sha256"]) or
            observed_mapping.get("plan_binding_sha256") != hashlib.sha256(json.dumps(
                mapping_selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()):
        raise ValueError("independent acceptance mapping snapshot is incomplete")
    observed_requirements = requirements(accepted_requirements, launch["planned_start_at"])
    if (not isinstance(observed_requirements, dict) or
            observed_requirements.get("scope") != "pinned-requirements-readback" or
            observed_requirements.get("issue_count") != len(accepted_requirements) or
            not isinstance(observed_requirements.get("snapshot_sha256"), str) or
            not DIGEST.fullmatch(observed_requirements["snapshot_sha256"])):
        raise ValueError("independent requirements snapshot is incomplete")
    pins["dispatch_revision"] = config["dispatch_revision"]
    observed_workflow = workflow(pins)
    gateway = config.get("gateway")
    selected_dispatch = gateway.get("provider_dispatch") if isinstance(gateway, dict) else None
    if selected_dispatch is not None and (not isinstance(selected_dispatch, dict) or
                                          selected_dispatch.get("source_revision") != pins["source_revision"]):
        raise ValueError("native provider dispatch source revision differs from campaign")
    observed_flow = flow({**gateway, "requirements": accepted_requirements,
                          "acceptance_mapping": mapping_selection})
    accepted_digest = hashlib.sha256(json.dumps(
        [(binding["issue_number"], binding["body_sha256"])
         for binding in sorted(accepted_requirements, key=lambda item: item["issue_number"])],
        separators=(",", ":")).encode()).hexdigest()
    if observed_flow.get("accepted_requirements_sha256") != accepted_digest:
        raise ValueError("native accepted plan requirement revisions differ from campaign")
    if observed_flow.get("accepted_mapping_sha256") != observed_mapping["plan_binding_sha256"]:
        raise ValueError("native accepted plan acceptance mapping differs from campaign")
    observed_checkpoint = checkpoint(root, manifest_path, pins["source_revision"])
    if observed_checkpoint.get("window_count") != observed_workflow.get("window_count"):
        raise ValueError("native checkpoint windows differ from independent workflow")
    operation = config.get("fixture_operation")
    if (not isinstance(operation, dict) or operation.get("campaign_run_id") != pins["run_id"] or
            operation.get("campaign_run_attempt") != pins["run_attempt"] or
            operation.get("source_revision") != pins["source_revision"] or
            operation.get("definition_revision") != pins["definition_revision"] or
            operation.get("pilot_node_id") != config.get("gateway", {}).get("node_id")):
        raise ValueError("native fixture operation differs from protected pilot pins")
    observed_repair, scenario = recovery_scenario.evaluate(operation, repair)
    if (not isinstance(observed_repair, dict) or observed_repair.get("scope") !=
            "independent-native-fixture-repair-observation" or
            any(observed_repair.get(name) != value for name, value in (
                ("campaign_run_id", pins["run_id"]), ("campaign_run_attempt", pins["run_attempt"]),
                ("source_revision", pins["source_revision"]), ("definition_revision", pins["definition_revision"]))) or
            not isinstance(observed_checkpoint.get("operation_id_sha256"), str) or
            not DIGEST.fullmatch(observed_checkpoint["operation_id_sha256"]) or
            observed_repair.get("invocation_sha256") == observed_checkpoint["operation_id_sha256"]):
        raise ValueError("native fixture repair differs from protected campaign pins or is the timed operation")
    observed_authority = authority(pins, config.get("authority"))
    return {**_pilot_pins(manifest), "scope": "live-source-measurement",
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "observations": {"workflow": observed_workflow, "gateway": observed_flow,
                             "checkpoint": observed_checkpoint, "authority": observed_authority,
                             "requirements": observed_requirements, "acceptance_mapping": observed_mapping,
                             "fixture_operation": observed_repair, "recovery_scenario": scenario}}


RECOVERY_CRITERIA = {
    "S07-AC-02": ("SCN-02", resume_campaign.qualify_recovery),
    "S07-AC-03": ("SCN-03", resume_campaign.qualify_compatibility),
    "S07-AC-04": ("SCN-04", resume_campaign.qualify_isolation),
}


def recovery_criterion(manifest, config, root, manifest_path, row, measure=None):
    criterion_id = row.get("criterion_id") if isinstance(row, dict) else None
    if criterion_id not in RECOVERY_CRITERIA:
        raise ValueError("S07 recovery criterion is not selected")
    scenario_id, qualify = RECOVERY_CRITERIA[criterion_id]
    if (row.get("scenario_id") != scenario_id or row.get("scenario_reference") !=
            "modules/insights/tests/devlake_poc/test_s07.py::" + {
                "SCN-02": "test_integrated_recovery", "SCN-03": "test_compatibility_recovery",
                "SCN-04": "test_end_to_end_isolation"}[scenario_id]):
        raise ValueError("S07 original recovery criterion differs from frozen mapping")
    campaign_id = resume_campaign.campaign_from_manifest(
        root, manifest_path, manifest["source_revision"], clock=resume_campaign._clock)
    native = (measure or collect)(manifest, config, root, manifest_path)
    if any(native.get(field) != value for field, value in _pilot_pins(manifest).items()):
        raise ValueError("S07 recovery native readback differs from campaign pins")
    observed = native.get("observations") if isinstance(native, dict) else None
    repair = observed.get("fixture_operation") if isinstance(observed, dict) else None
    checkpoint = observed.get("checkpoint") if isinstance(observed, dict) else None
    scenario = observed.get("recovery_scenario") if isinstance(observed, dict) else None
    if (not isinstance(repair, dict) or not isinstance(checkpoint, dict) or
            scenario != recovery_scenario.receipt(repair) or
            checkpoint.get("window_count") != resume_campaign.WINDOWS):
        raise ValueError("S07 recovery has no native fixture or checkpoint witness")
    qualified = qualify(root, campaign_id, manifest["source_revision"], clock=resume_campaign._clock)
    if (qualified.get("status") != "pass" or qualified.get("scenario") != scenario_id or
            qualified.get("batch_count") != checkpoint["window_count"] or
            any(qualified.get(field) != checkpoint.get(field)
                for field in ("checkpoint_sha256", "report_sha256"))):
        raise ValueError("S07 recovery did not qualify against the sealed checkpoint")
    return {**_pilot_pins(manifest), "criterion_id": criterion_id, "scenario_id": scenario_id,
            "observer": "independent-native-recovery-source", "evidence_ref": row["scenario_reference"],
            "outcome": "pass", "observations": {
                "native_recovery": {"fixture_operation": repair, "recovery_scenario": scenario,
                                    "checkpoint": checkpoint, "qualification": qualified}}}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Measure native plan and recovery readbacks")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--criterion-id")
    parser.add_argument("--plan", type=Path)
    args = parser.parse_args(argv)
    try:
        manifest = private_json(args.manifest)
        config = private_json(args.config)
        if config.get("observer_revision") != args.revision or not SHA.fullmatch(args.revision):
            raise ValueError("native observer differs from selected revision")
        if args.criterion_id:
            import result_criterion_source
            if args.plan is None or manifest.get("acceptance_mapping_sha256") != hashlib.sha256(
                    args.plan.read_bytes()).hexdigest():
                raise ValueError("criterion inventory differs from selected source")
            plan = json.loads(args.plan.read_text())
            row = next((row for row in plan["criteria"] if row["criterion_id"] == args.criterion_id), None)
            if args.criterion_id in RECOVERY_CRITERIA:
                result = recovery_criterion(manifest, config, args.root, args.manifest, row)
            elif args.criterion_id.startswith("S06-AC-"):
                result = result_criterion_source.observe_projection(manifest, row, config.get("result_projection"))
            elif args.criterion_id.startswith("S13-AC-"):
                result = result_criterion_source.observe_policy(manifest, row, config.get("current_policy"))
            elif args.criterion_id in ("S08-AC-01", "S08-AC-02"):
                import recommendation_source
                result = next(item for item in recommendation_source.observe(
                    manifest, plan, config.get("recommendations"))
                    if item["criterion_id"] == args.criterion_id)
            else:
                raise ValueError("protected criterion source is unavailable")
        else:
            result = collect(manifest, config, args.root, args.manifest)
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"FAIL native source: {error if isinstance(error, ValueError) else 'source unavailable or invalid'}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
