"""Read closure requirements and human decisions without waiting for its verdict."""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import criterion_producers
import native_source
import source_reader
from verify_campaign import _instant, _pilot_pins


def _dispatch_binding(base, gateway, selected, correlation, read):
    pages = []
    actions = []
    executions = set()
    total = None
    offset = 0
    while total is None or offset < total:
        url = base + f"/execution?limit=200&offset={offset}"
        page, digest = read(url, gateway["authorization"], gateway["allowed_hosts"])
        rows = page.get("executions") if isinstance(page, dict) else None
        if (not isinstance(rows, list) or page.get("legacy") is not False or
                page.get("flow_id") != gateway["flow_id"] or page.get("offset") != offset or
                type(page.get("total")) is not int or not 0 < page["total"] <= native_source.MAX_FLOW_EXECUTIONS or
                (total is not None and page["total"] != total) or len(rows) != min(200, page["total"] - offset) or
                not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("closure dispatch inventory is missing or truncated")
        total = page["total"]
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or
                    row["id"] in executions or row.get("action_overflow") is not False or
                    not isinstance(row.get("actions"), list) or
                    len(row["actions"]) > native_source.MAX_ACTIONS_PER_EXECUTION or
                    any(not isinstance(action, dict) or not isinstance(action.get("id"), str) or
                        not action["id"] for action in row["actions"])):
                raise ValueError("closure dispatch inventory is missing or truncated")
            executions.add(row["id"])
            actions.extend(row["actions"])
        pages.append((url, page, digest))
        offset += len(rows)
    if len({action["id"] for action in actions}) != len(actions):
        raise ValueError("closure dispatch inventory repeats an action")
    correlation_digest = hashlib.sha256(correlation.encode()).hexdigest()
    suffix = ("initial" if selected["run_attempt"] == "1" else
              f"rerun:{selected['run_id']}:{int(selected['run_attempt']) - 1}")
    operation_key = f"delivery-dispatch:{selected['source_revision']}:{suffix}"
    matches = [action for action in actions if action.get("dispatch_correlation_sha256") == correlation_digest and
               action.get("operation_key") == operation_key]
    if len(matches) != 1:
        raise ValueError("closure native operation is missing or ambiguous in selected flow")
    action = matches[0]
    if (action.get("kind") != "delivery_workflow_dispatch" or
            action.get("status") not in ("prepared", "dispatched", "succeeded", "unknown") or
            action.get("receipt_ref") not in (None, "github/actions/runs/" + selected["run_id"])):
        raise ValueError("closure native dispatch differs from bound current job")
    current_digest = hashlib.sha256(action["id"].encode()).hexdigest()
    for observed in actions:
        if (not isinstance(observed.get("operation_key"), str) or not observed["operation_key"] or
                not isinstance(observed.get("kind"), str) or not observed["kind"] or
                observed.get("status") not in ("prepared", "dispatched", "succeeded", "failed", "unknown") or
                type(observed.get("attempt")) is not int or observed["attempt"] < 0 or
                type(observed.get("resolved")) is not bool or
                observed["resolved"] != (observed["status"] in ("succeeded", "failed")) or
                (observed.get("receipt_ref") is not None and
                 (not isinstance(observed["receipt_ref"], str) or not observed["receipt_ref"]))):
            raise ValueError("closure operation state is missing or inconsistent")
    others = [observed for observed in actions if observed["id"] != action["id"]]
    operations = {"scope": "native-closure-operation-inventory", "observed_action_count": len(actions),
                  "current_dispatch_sha256": current_digest,
                  "unresolved_count": sum(not observed["resolved"] for observed in others),
                  "unverified_success_count": sum(observed["status"] == "succeeded" for observed in others),
                  "failed_count": sum(observed["status"] == "failed" for observed in others),
                  "actions_sha256": hashlib.sha256(json.dumps(
                      sorted(actions, key=lambda observed: observed["id"]), sort_keys=True,
                      separators=(",", ":")).encode()).hexdigest()}
    return pages, current_digest, operations, others


def _verify_closure_attempts(actions, selected, correlation, started, ended, request, *, phase="closure", seen_actions=None):
    correlation_digest = hashlib.sha256(correlation.encode()).hexdigest()
    workflow = "insights-poc-finalize.yml" if phase == "closure" else "devlake-poc-qualify.yml"
    maximum_attempt = int(selected["run_attempt"]) - (phase == "closure")
    attempts = set()
    seen_actions = set() if seen_actions is None else seen_actions
    observations = []
    verified = 0
    failed = 0
    for action in actions:
        if (action["kind"] != "delivery_workflow_dispatch" or action["status"] != "succeeded" or
                action.get("dispatch_correlation_sha256") != correlation_digest):
            continue
        key = re.fullmatch(r"delivery-dispatch:([0-9a-f]{40}):(initial|rerun:([1-9][0-9]*):([1-9][0-9]*))",
                           action["operation_key"])
        if key is None or key[1] != selected["source_revision"]:
            continue
        attempt = 1 if key[2] == "initial" else int(key[4]) + 1
        if (attempt > maximum_attempt or
                (key[3] is not None and key[3] != selected["run_id"]) or
                action.get("receipt_ref") not in (None, "github/actions/runs/" + selected["run_id"])):
            raise ValueError(f"settled {phase} attempt differs from selected native operation")
        if attempt in attempts or action["id"] in seen_actions:
            raise ValueError(f"settled {phase} attempt was reused across native actions")
        attempts.add(attempt)
        seen_actions.add(action["id"])
        path = f"repos/{source_reader.REPOSITORY}/actions/runs/{selected['run_id']}/attempts/{attempt}"
        run, digest = native_source.github_read(path, request)
        observed_workflow = str(run.get("path", "")).split("@", 1)[0].removeprefix(source_reader.REPOSITORY + "/")
        if (type(run.get("id")) is not int or run["id"] != int(selected["run_id"]) or
                type(run.get("run_attempt")) is not int or run["run_attempt"] != attempt or
                run.get("head_sha") != selected["dispatch_revision"] or run.get("event") != "workflow_dispatch" or
                observed_workflow != ".github/workflows/" + workflow or
                not isinstance(run.get("repository"), dict) or not isinstance(run.get("head_repository"), dict) or
                run.get("repository", {}).get("full_name") != source_reader.REPOSITORY or
                run.get("head_repository", {}).get("full_name") != source_reader.REPOSITORY or
                run.get("display_title") != "ADP deployment " + correlation or
                run.get("status") not in ("queued", "in_progress", "completed") or
                run.get("conclusion") not in (None, "success", "failure", "neutral", "cancelled", "skipped",
                                              "timed_out", "action_required", "stale", "startup_failure") or
                (run["status"] == "completed") != (run.get("conclusion") is not None)):
            raise ValueError(f"settled {phase} attempt readback differs from selected native operation")
        if not _instant(started) <= _instant(run.get("created_at")) <= _instant(run.get("updated_at")) <= _instant(ended):
            raise ValueError(f"settled {phase} attempt readback is outside the observation window")
        if phase == "pilot" and attempt == maximum_attempt and (
                run["status"] != "completed" or run["conclusion"] != "success" or
                _instant(run["created_at"]) != _instant(started)):
            raise ValueError("settled pilot attempt differs from successful pinned pilot")
        if run["status"] == "completed":
            verified += 1
            if run["conclusion"] != "success":
                failed += 1
        observations.append((path, run, digest))
    for path, run, digest in observations:
        repeated, repeated_digest = native_source.github_read(path, request)
        if repeated != run or repeated_digest != digest:
            raise ValueError(f"settled {phase} attempt changed during independent readback")
    return {"verified_dispatch_count": verified, "failed_workflow_count": failed,
            "provider_runs_sha256": hashlib.sha256(json.dumps(
                sorted((path, digest) for path, _, digest in observations), separators=(",", ":")).encode()).hexdigest()}


def _verify_pilot_attempts(actions, pilot, run, selected, started, ended, request, seen_actions):
    title = run.get("display_title")
    match = re.fullmatch(r"ADP deployment (orch:[0-9a-f-]{36})", title) if isinstance(title, str) else None
    correlation = match[1] if match else None
    correlation_digest = hashlib.sha256(correlation.encode()).hexdigest() if correlation else None
    candidates = [action for action in actions if action["kind"] == "delivery_workflow_dispatch" and
                  action["status"] == "succeeded" and (
                      action.get("receipt_ref") == "github/actions/runs/" + pilot["run_id"] or
                      correlation_digest is not None and action.get("dispatch_correlation_sha256") == correlation_digest)]
    if not candidates:
        return None
    if (correlation is None or pilot["run_id"] == selected["run_id"] or
            not isinstance(pilot.get("source_revision"), str) or not re.fullmatch(r"[a-f0-9]{40}", pilot["source_revision"])):
        raise ValueError("settled pilot attempt lacks distinct pinned source or correlation")
    return _verify_closure_attempts(candidates, pilot, correlation, started, ended, request,
                                    phase="pilot", seen_actions=seen_actions)


def evaluate(manifest, snapshot, authority=None):
    from jsonschema import Draft202012Validator

    schema = json.loads(Path(__file__).with_name("campaign.schema.json").read_text())
    validator = Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/closure_native_snapshot"})
    pins = _pilot_pins(manifest)
    requirements = manifest.get("requirements")
    if (not validator.is_valid(snapshot) or
            any(snapshot[field] != pins[field] for field in ("source_revision", "definition_revision", "run_id", "run_attempt")) or
            not isinstance(requirements, list) or len(requirements) != 14 or
            any(not isinstance(item, dict) or type(item.get("issue_number")) is not int or item["issue_number"] < 1 or
                not isinstance(item.get("body_sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", item["body_sha256"])
                for item in requirements) or len({item["issue_number"] for item in requirements}) != len(requirements)):
        raise ValueError("closure native evaluation lacks pinned requirements or snapshot")
    expected_requirements = hashlib.sha256(json.dumps(
        [(item["issue_number"], item["body_sha256"]) for item in sorted(requirements, key=lambda item: item["issue_number"])],
        separators=(",", ":")).encode()).hexdigest()
    mapping_binding = {"source_revision": pins["source_revision"], "mapping_sha256": manifest.get("acceptance_mapping_sha256")}
    mapping = snapshot["acceptance_mapping"]
    if (snapshot["accepted_requirements_sha256"] != expected_requirements or
            any(mapping.get(field) != value for field, value in mapping_binding.items()) or
            mapping["plan_binding_sha256"] != hashlib.sha256(json.dumps(
                mapping_binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest() or
            _instant(snapshot["window_started_at"]) > _instant(snapshot["observed_at"])):
        raise ValueError("closure native evaluation differs from accepted requirements or mapping")
    if authority is not None:
        authority_schema = schema["$defs"]["closure_receipt"]["properties"]["closure_authority"]
        if (not Draft202012Validator({"$defs": schema["$defs"], **authority_schema}).is_valid(authority) or
                any(authority[field] != snapshot[field] for field in
                    ("source_revision", "definition_revision", "dispatch_revision", "run_id", "run_attempt"))):
            raise ValueError("closure native evaluation differs from current job authority")
    operations = snapshot.get("operations")
    if operations is not None and (
            operations["current_dispatch_sha256"] != snapshot["dispatch_action_sha256"] or
            operations["observed_action_count"] != 1 + operations["unresolved_count"] +
            operations["unverified_success_count"] + operations["failed_count"] +
            operations.get("verified_dispatch_count", 0) or
            operations.get("failed_workflow_count", 0) > operations.get("verified_dispatch_count", 0)):
        raise ValueError("closure operation counts or current dispatch differ")
    predicates = {"requirements_snapshot_matches": "pass",
                  "human_interventions": "fail" if snapshot["human_decisions"]["decision_count"] else "pass",
                  "current_job_authority": "pass" if authority is not None else "incomplete",
                  "operation_readback": "pass" if operations is not None and not (
                      operations["unresolved_count"] or operations["unverified_success_count"]) else "incomplete"}
    return {"scope": "closure-native-predicate-evaluation",
            "status": next(status for status in ("fail", "incomplete", "pass") if status in predicates.values()),
            "predicates": predicates,
            "snapshot_sha256": hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


def collect(manifest, selected, config, read=None, request=None, clock=lambda: datetime.now(timezone.utc)):
    read = native_source.gateway_read if read is None else read
    request = source_reader._github if request is None else request
    pins = _pilot_pins(manifest)
    if (not isinstance(selected, dict) or not isinstance(config, dict) or
            any(selected.get(field) != pins[field] for field in
                ("source_revision", "definition_revision", "run_id", "run_attempt")) or
            any(not isinstance(selected.get(field), str) or not re.fullmatch(r"[1-9][0-9]{0,18}", selected[field])
                for field in ("run_id", "run_attempt")) or
            any(not isinstance(selected.get(field), str) or
                not re.fullmatch(r"[0-9a-f]{40}", selected[field]) or config.get(field) != selected[field]
                for field in ("source_revision", "definition_revision", "dispatch_revision"))):
        raise ValueError("closure native snapshot revision or run pins differ")
    gateway = config.get("gateway")
    if (not isinstance(gateway, dict) or
            not isinstance(gateway.get("url"), str) or
            gateway["url"] != "https://" + urlsplit(gateway["url"]).netloc or
            not isinstance(gateway.get("allowed_hosts"), list) or not gateway["allowed_hosts"] or
            not isinstance(gateway.get("authorization"), str) or
            not gateway["authorization"].startswith("Bearer ") or
            not isinstance(gateway.get("flow_id"), str) or
            not re.fullmatch(r"[0-9a-f-]{36}", gateway["flow_id"]) or
            type(gateway.get("plan_version")) is not int or gateway["plan_version"] < 1 or
            not isinstance(gateway.get("plan_hash"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", gateway["plan_hash"]) or
            not isinstance(gateway.get("decision_id"), str) or not 1 <= len(gateway["decision_id"]) <= 128):
        raise ValueError("closure accepted plan selection is incomplete")
    requirements = manifest.get("requirements")
    mapping_digest = manifest.get("acceptance_mapping_sha256")
    if (not isinstance(requirements, list) or not requirements or
            config.get("requirements") != requirements or
            not isinstance(mapping_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", mapping_digest) or
            config.get("acceptance_mapping_sha256") != mapping_digest):
        raise ValueError("closure native requirements or mapping selection differs")
    mapping_binding = {"source_revision": selected["source_revision"], "mapping_sha256": mapping_digest}
    correlation = config.get("correlation")
    if not isinstance(correlation, str) or not re.fullmatch(r"orch:[0-9a-f-]{36}", correlation):
        raise ValueError("closure native operation correlation is missing")
    base = gateway["url"] + "/api/orchestration/flows/" + quote(gateway["flow_id"], safe="")
    plans_url = base + "/plans"
    plans, plans_digest = read(plans_url, gateway["authorization"], gateway["allowed_hosts"])
    if (not isinstance(plans, list) or not plans or any(not isinstance(plan, dict) for plan in plans) or
            not isinstance(plans_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", plans_digest)):
        raise ValueError("closure accepted plan inventory is unavailable")
    current = [plan for plan in plans if plan.get("accepted_by_decision_id") and plan.get("superseded_at") is None]
    if (len(current) != 1 or current[0].get("version") != gateway["plan_version"] or
            current[0].get("plan_hash") != gateway["plan_hash"] or
            current[0].get("accepted_by_decision_id") != gateway["decision_id"]):
        raise ValueError("closure accepted plan is missing, superseded or changed")
    plan = current[0].get("plan_document")
    if (not isinstance(plan, dict) or plan.get("intent_ref") != "8887" or
            plan.get("acceptance_mapping") != mapping_binding):
        raise ValueError("closure accepted plan mapping differs")
    execution_pages, action_digest, operations, other_actions = _dispatch_binding(base, gateway, selected, correlation, read)
    pilot = manifest.get("pilot")
    if (not isinstance(pilot, dict) or
            any(not isinstance(pilot.get(field), str) or not re.fullmatch(r"[1-9][0-9]{0,18}", pilot[field])
                for field in ("run_id", "run_attempt")) or
            not isinstance(pilot.get("dispatch_revision"), str) or
            not re.fullmatch(r"[0-9a-f]{40}", pilot["dispatch_revision"])):
        raise ValueError("closure native snapshot lacks its pinned pilot")
    pilot_path = f"repos/{source_reader.REPOSITORY}/actions/runs/{pilot['run_id']}"
    run, run_digest = native_source.github_read(pilot_path, request)
    if (run.get("id") != int(pilot["run_id"]) or run.get("run_attempt") != int(pilot["run_attempt"]) or
            run.get("head_sha") != pilot["dispatch_revision"] or run.get("event") != "workflow_dispatch" or
            run.get("status") != "completed" or run.get("conclusion") != "success" or
            str(run.get("path", "")).split("@", 1)[0] not in (
                ".github/workflows/devlake-poc-qualify.yml",
                source_reader.REPOSITORY + "/.github/workflows/devlake-poc-qualify.yml")):
        raise ValueError("closure human-decision window differs from the pilot workflow")
    started = _instant(run.get("created_at")).astimezone(timezone.utc).isoformat()
    observed_requirements = criterion_producers.requirements_snapshot(requirements, started, request)
    accepted_requirements = criterion_producers.accepted_requirement_revisions(plan, requirements)
    observed_mapping = criterion_producers.acceptance_inventory_snapshot(
        selected["source_revision"], mapping_digest, requirements, mapping_binding, started, request)
    moment = clock()
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        raise ValueError("closure snapshot observation time is invalid")
    ended = moment.astimezone(timezone.utc).isoformat()
    seen_actions = set()
    operations.update(_verify_closure_attempts(other_actions, selected, correlation, started, ended, request,
                                               seen_actions=seen_actions))
    pilot_operations = _verify_pilot_attempts(other_actions, pilot, run, selected, started, ended, request, seen_actions)
    if pilot_operations is not None:
        for field in ("verified_dispatch_count", "failed_workflow_count"):
            operations[field] += pilot_operations[field]
        operations["provider_runs_sha256"] = hashlib.sha256(json.dumps(
            {"closure": operations["provider_runs_sha256"], "pilot": pilot_operations["provider_runs_sha256"]},
            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    operations["unverified_success_count"] -= operations["verified_dispatch_count"]
    decisions = criterion_producers.human_decisions(
        {**gateway, "window_started_at": started, "window_ended_at": ended}, read)
    confirmed_plans, confirmed_digest = read(plans_url, gateway["authorization"], gateway["allowed_hosts"])
    confirmed_run, confirmed_run_digest = native_source.github_read(pilot_path, request)
    if (confirmed_plans != plans or confirmed_digest != plans_digest or
            confirmed_run != run or confirmed_run_digest != run_digest):
        raise ValueError("closure native inputs changed during readback")
    for url, page, digest in execution_pages:
        confirmation, confirmed_digest = read(url, gateway["authorization"], gateway["allowed_hosts"])
        if confirmation != page or confirmed_digest != digest:
            raise ValueError("closure native dispatch changed during readback")
    return {"scope": "independent-closure-native-snapshot", **{field: selected[field] for field in (
                "source_revision", "definition_revision", "dispatch_revision", "run_id", "run_attempt")},
            "window_started_at": started, "observed_at": ended,
            "pilot_workflow_sha256": run_digest, "plans_sha256": plans_digest,
            "accepted_plan_hash": gateway["plan_hash"], "accepted_plan_version": gateway["plan_version"],
            "accepted_decision_sha256": hashlib.sha256(gateway["decision_id"].encode()).hexdigest(),
            "dispatch_action_sha256": action_digest,
            "execution_sha256": hashlib.sha256(json.dumps(
                [digest for _, _, digest in execution_pages], separators=(",", ":")).encode()).hexdigest(),
            "accepted_requirements_sha256": accepted_requirements,
            "requirements": observed_requirements, "acceptance_mapping": observed_mapping,
            "human_decisions": decisions, "operations": operations}
