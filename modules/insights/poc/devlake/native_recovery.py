"""Independently observe a consent-pinned native operations repair and fixture successor."""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

import source_reader
from verify_campaign import _instant


SHA = re.compile(r"[0-9a-f]{40}\Z")
IDENTIFIER = re.compile(r"[0-9a-f-]{36}\Z")
INVOCATION = re.compile(r"orch:[0-9a-f-]{36}\Z")


def _document(path, request):
    raw = request(path)
    if not isinstance(raw, bytes) or len(raw) > 1024 * 1024:
        raise ValueError("native fixture provider response is unavailable")
    try:
        result = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("native fixture provider response is invalid") from error
    if not isinstance(result, dict):
        raise ValueError("native fixture provider response is invalid")
    return result


def _one(actions, kind, expected_fields=None):
    matching = [action for action in actions if action.get("kind") == kind and
                action.get("status") == "succeeded" and
                isinstance(action.get("fields"), dict) and
                all(action["fields"].get(name) == value for name, value in (expected_fields or {}).items())]
    if len(matching) != 1:
        raise ValueError("native fixture action is missing or ambiguous")
    action = matching[0]
    created = _instant(action.get("created_at"))
    if action.get("observed_at") is not None and _instant(action["observed_at"]) < created:
        raise ValueError("native fixture action observation precedes its record")
    return action


def _provider_follows_action(action_time, provider_time):
    action = _instant(action_time)
    provider = _instant(provider_time)
    if isinstance(provider_time, str) and re.search(r"(?:Z|[+-]\d\d:\d\d)$", provider_time) and "." not in provider_time:
        return action.replace(microsecond=0) <= provider
    return action <= provider


def validate_config(config):
    if (not isinstance(config, dict) or any(not isinstance(config.get(name), str) or not config[name]
            for name in ("url", "authorization", "flow_id", "node_id", "successor_node_id", "pilot_node_id",
                         "invocation_id", "head", "merge_sha", "release_workflow", "release_dispatch_revision",
                         "failed_dispatch_revision", "source_revision", "definition_revision", "worker_operation_id",
                         "campaign_run_id", "campaign_run_attempt", "repair_base_revision",
                         "release_job", "repository_id", "ci_run_id", "release_run_id", "failed_run_id")) or
            any(not IDENTIFIER.fullmatch(config[name]) for name in ("flow_id", "node_id", "successor_node_id", "pilot_node_id")) or
            len({config[name] for name in ("node_id", "successor_node_id", "pilot_node_id")}) != 3 or
            not INVOCATION.fullmatch(config["invocation_id"]) or
            not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                             config["worker_operation_id"]) or
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml", config["release_workflow"]) or
            any(not config[name].isdecimal() or int(config[name]) < 1
                for name in ("campaign_run_id", "campaign_run_attempt")) or
            any(not SHA.fullmatch(config[name]) for name in ("head", "merge_sha", "release_dispatch_revision", "failed_dispatch_revision",
                                             "source_revision", "definition_revision", "repair_base_revision")) or
            not isinstance(config.get("allowed_hosts"), list) or not config["allowed_hosts"] or
            not isinstance(config.get("cycle"), int) or type(config["cycle"]) is not int or config["cycle"] < 1 or
            any(not isinstance(config.get(name), int) or type(config[name]) is not int or config[name] < 1
                for name in ("pull_number", "ci_attempt", "release_attempt", "failed_attempt", "repair_cycle")) or
            not all(config[name].isdecimal() and int(config[name]) > 0 for name in ("repository_id", "ci_run_id", "release_run_id", "failed_run_id")) or
            not isinstance(config.get("required_checks"), list) or not config["required_checks"] or
            len(config["required_checks"]) != len(set(config["required_checks"])) or
            any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_. /-]{1,100}", name)
                for name in config["required_checks"])):
        raise ValueError("protected native fixture operation pins are incomplete")
    parsed = urlsplit(config["url"])
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment or parsed.query or
            parsed.path not in ("", "/") or parsed.port not in (None, 443) or parsed.hostname not in config["allowed_hosts"]):
        raise ValueError("native fixture gateway is not approved HTTPS")


def preflight(config, manifest, fixture_config=None):
    if not isinstance(config, dict) or not isinstance(manifest, dict):
        raise ValueError("protected native fixture operation is unavailable")
    operation = config.get("fixture_operation")
    validate_config(operation)
    if (any(operation[name] != manifest.get(field) for name, field in (
            ("campaign_run_id", "run_id"), ("campaign_run_attempt", "run_attempt"),
            ("source_revision", "source_revision"), ("definition_revision", "definition_revision"))) or
            not isinstance(config.get("gateway"), dict) or
            config["gateway"].get("node_id") != operation["pilot_node_id"]):
        raise ValueError("protected native fixture differs from the pinned campaign")
    if fixture_config is not None:
        fixtures = fixture_config.get("fixtures") if isinstance(fixture_config, dict) else None
        workflow = fixtures.get("workflow") if isinstance(fixtures, dict) else None
        if (not isinstance(workflow, dict) or
                not isinstance(fixture_config.get("native_worker_consent_ref"), str) or
                not fixture_config["native_worker_consent_ref"] or
                fixture_config.get("campaign_run_id") != operation["campaign_run_id"] or
                fixture_config.get("source_revision") != operation["source_revision"] or
                fixture_config.get("definition_revision") != operation["definition_revision"] or
                workflow.get("run_id") != operation["failed_run_id"] or
                workflow.get("run_attempt") != operation["failed_attempt"] or
                workflow.get("dispatch_revision") != operation["failed_dispatch_revision"] or
                workflow.get("workflow") != ".github/workflows/" + operation["release_workflow"] or
                workflow.get("job") != operation["release_job"] or
                workflow.get("display_title") != "ADP deployment " + operation["invocation_id"]):
            raise ValueError("protected fixture interruption differs from native release")
    return operation


def observe(config, read=None, request=source_reader._github):
    validate_config(config)
    if read is None:
        from native_source import gateway_read
        read = gateway_read
    base = config["url"].rstrip("/") + "/api/orchestration/flows/" + quote(config["flow_id"], safe="")
    url = (base + "/nodes/" + quote(config["node_id"], safe="") +
           "/operations-fixture-evidence?cycle=" + str(config["cycle"]) +
           "&successor_node_id=" + quote(config["successor_node_id"], safe="") +
           "&control_renewal=true&worker_operation_id=" + quote(config["worker_operation_id"], safe=""))
    evidence, gateway_digest = read(url, config["authorization"], config["allowed_hosts"])
    if (not isinstance(evidence, dict) or evidence.get("contract") != "operations-fixture-evidence-v1" or
            any(evidence.get(name) != config[name] for name in ("flow_id", "node_id", "cycle")) or
            evidence.get("node_state") != "passed" or evidence.get("execution_status") != "concluded" or
            not isinstance(evidence.get("continuation"), dict) or
            evidence["continuation"].get("claim_generation_advanced") is not True or
            any(not isinstance(evidence["continuation"].get(name), str) or
                not re.fullmatch(r"[0-9a-f]{64}", evidence["continuation"][name])
                for name in ("worker_report_sha256", "continuation_decision_sha256", "failure_decision_sha256")) or
            not isinstance(evidence.get("credential_renewal"), dict) or
            evidence["credential_renewal"].get("worker_report_sha256") != evidence["continuation"].get("worker_report_sha256") or
            type(evidence["credential_renewal"].get("credential_epoch")) is not int or
            not 1 < evidence["credential_renewal"]["credential_epoch"] <= 1000000 or
            not isinstance(evidence["credential_renewal"].get("rotation_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", evidence["credential_renewal"]["rotation_sha256"]) or
            not isinstance(evidence.get("worker_exit"), dict) or
            evidence["worker_exit"].get("worker_report_sha256") != evidence["continuation"].get("worker_report_sha256") or
            evidence["worker_exit"].get("operation_sha256") != hashlib.sha256(config["worker_operation_id"].encode()).hexdigest() or
            any(evidence["worker_exit"].get(field) != config[field]
                for field in ("source_revision", "definition_revision")) or
            not isinstance(evidence["worker_exit"].get("exit_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", evidence["worker_exit"]["exit_sha256"]) or
            not isinstance(evidence.get("successor"), dict) or
            evidence["successor"].get("node_id") != config["successor_node_id"] or
            evidence["successor"].get("observed_after_result") is not True or
            not isinstance(evidence.get("actions"), list) or not 1 <= len(evidence["actions"]) <= 100):
        raise ValueError("native fixture operation or non-pilot successor is not verified")
    actions = evidence["actions"]
    if any(not isinstance(action, dict) for action in actions):
        raise ValueError("native fixture action inventory is malformed")
    failed_dispatches = [action for action in actions if action.get("kind") == "operations_native_release_dispatch" and
                         action.get("status") in ("unknown", "failed", "succeeded") and
                         isinstance(action.get("fields"), dict) and
                         all(action["fields"].get(name) == value for name, value in (
                             ("workflow", config["release_workflow"]),
                             ("source_revision", config["source_revision"]),
                             ("definition_revision", config["definition_revision"]),
                             ("dispatch_revision", config["failed_dispatch_revision"]),
                             ("invocation_sha256", hashlib.sha256(config["invocation_id"].encode()).hexdigest()),
                             ("release_run_id", int(config["failed_run_id"])),
                             ("release_run_attempt", config["failed_attempt"])))]
    if len(failed_dispatches) != 1 or not failed_dispatches[0].get("created_at"):
        raise ValueError("native fixture failed workflow is not correlated with the release action")
    repair = _one(actions, "operations_repair_pr", {"pull_number": config["pull_number"],
                                                     "head": config["head"], "base": config["repair_base_revision"]})
    worker_retired_at = _instant(evidence["worker_exit"].get("retired_at"))
    if not _instant(failed_dispatches[0]["created_at"]) <= worker_retired_at < _instant(repair["created_at"]):
        raise ValueError("native worker interruption is outside the approved repair window")
    merge = _one(actions, "operations_repair_merge", {"pull_number": config["pull_number"],
                                                        "head": config["head"], "merge_sha": config["merge_sha"]})
    release = _one(actions, "operations_native_release_dispatch", {"workflow": config["release_workflow"],
                                                                 "source_revision": config["merge_sha"],
                                                                 "dispatch_revision": config["release_dispatch_revision"],
                                                                 "invocation_sha256": hashlib.sha256(config["invocation_id"].encode()).hexdigest(),
                                                                 "release_run_id": int(config["release_run_id"]),
                                                                 "release_run_attempt": config["release_attempt"]})
    correlated = _one(actions, "correlated_workflow_observation", {"run_id": int(config["release_run_id"]),
                                                                    "run_attempt": config["release_attempt"],
                                                                    "source_revision": config["merge_sha"]})
    workflow = _one(actions, "deployment_workflow", {"runtime_verified": True})
    verification = _one(actions, "deployment_verification", {"source_revision": config["merge_sha"]})
    if any(not isinstance(action.get("fields"), dict) for action in (repair, merge, release, correlated, workflow, verification)):
        raise ValueError("native fixture action fields are unavailable")
    pull_ref = f"github/{source_reader.REPOSITORY}/pull/{config['pull_number']}"
    if (repair.get("receipt_ref") != pull_ref or merge.get("receipt_ref") != pull_ref or
            repair.get("fields") != {"pull_number": config["pull_number"], "head": config["head"],
                                     "base": config["repair_base_revision"], "checks_verified": True, "repair_cycle": config["repair_cycle"]} or
            any(merge.get("fields", {}).get(name) != value for name, value in (
                ("pull_number", config["pull_number"]), ("head", config["head"]),
                ("merge_sha", config["merge_sha"]),
                ("before_source_revision", config["source_revision"]),
                ("before_definition_revision", config["definition_revision"]),
                ("invocation_sha256", hashlib.sha256(config["invocation_id"].encode()).hexdigest()))) or
            any(release.get("fields", {}).get(name) != value for name, value in (
                ("workflow", config["release_workflow"]), ("source_revision", config["merge_sha"]),
                ("dispatch_revision", config["release_dispatch_revision"]))) or
            any(correlated.get("fields", {}).get(name) != value for name, value in (
                ("run_id", int(config["release_run_id"])), ("run_attempt", config["release_attempt"]),
                ("source_revision", config["merge_sha"]))) or
            workflow.get("fields", {}).get("runtime_verified") is not True or
            verification.get("fields", {}).get("source_revision") != config["merge_sha"] or
            not all(_instant(first["created_at"]) <= _instant(second["created_at"])
                    for first, second in zip((repair, merge, release, correlated, workflow),
                                             (merge, release, correlated, workflow, verification)))):
        raise ValueError("native fixture repair, verified merge or changed release is disconnected")
    tasks = [action for action in actions if action.get("kind") == "operations_task" and
             action.get("status") == "succeeded" and isinstance(action.get("fields"), dict) and
             action["fields"].get("repair_cycle") == config["repair_cycle"] and
             action["fields"].get("state") == "done"]
    ordered_tasks = sorted(tasks, key=lambda action: _instant(action.get("created_at")))
    if (len(ordered_tasks) != 6 or
            [action["fields"].get("stage") for action in ordered_tasks] !=
            ["diagnose", "repair", "test", "publish", "deploy", "verify"]):
        raise ValueError("native fixture mediated repair sequence is incomplete")
    api = f"repos/{source_reader.REPOSITORY}"
    failed_run = _document(f"{api}/actions/runs/{config['failed_run_id']}/attempts/{config['failed_attempt']}", request)
    latest_failed_run = _document(f"{api}/actions/runs/{config['failed_run_id']}", request)
    restarted_jobs = _document(f"{api}/actions/runs/{config['failed_run_id']}/attempts/{config['failed_attempt'] + 1}/jobs?per_page=100", request)
    restarted_rows = restarted_jobs.get("jobs")
    if (not isinstance(restarted_rows, list) or restarted_jobs.get("total_count") != len(restarted_rows) or
            len([job for job in restarted_rows if isinstance(job, dict) and
                 job.get("run_id") == int(config["failed_run_id"]) and job.get("name") == config["release_job"] and
                 job.get("status") == "completed" and job.get("conclusion") == "success" and job.get("runner_name")]) != 1):
        raise ValueError("native fixture workflow rerun job is not observed")
    if (latest_failed_run.get("id") != int(config["failed_run_id"]) or
            latest_failed_run.get("run_attempt") != config["failed_attempt"] + 1 or
            latest_failed_run.get("head_sha") != config["failed_dispatch_revision"] or
            latest_failed_run.get("status") != "completed" or latest_failed_run.get("conclusion") != "success" or
            not isinstance(latest_failed_run.get("repository"), dict) or
            latest_failed_run["repository"].get("id") != int(config["repository_id"])):
        raise ValueError("native fixture workflow rerun is missing or foreign")
    if (config["failed_run_id"] == config["release_run_id"] or
            failed_run.get("id") != int(config["failed_run_id"]) or
            failed_run.get("run_attempt") != config["failed_attempt"] or
            failed_run.get("head_sha") != config["failed_dispatch_revision"] or
            failed_run.get("event") != "workflow_dispatch" or
            failed_run.get("status") != "completed" or
            failed_run.get("conclusion") not in ("cancelled", "timed_out") or
            failed_run.get("display_title") != "ADP deployment " + config["invocation_id"] or
            str(failed_run.get("path", "")).split("@", 1)[0] not in (
                f".github/workflows/{config['release_workflow']}",
                f"{source_reader.REPOSITORY}/.github/workflows/{config['release_workflow']}") or
            not isinstance(failed_run.get("repository"), dict) or
            failed_run["repository"].get("id") != int(config["repository_id"]) or
            not _provider_follows_action(failed_dispatches[0]["created_at"], failed_run.get("created_at")) or
            not _instant(failed_run.get("created_at")) < _instant(failed_run.get("updated_at")) < _instant(repair["created_at"])):
        raise ValueError("native fixture workflow loss is absent or uncorrelated")
    failed_jobs = _document(f"{api}/actions/runs/{config['failed_run_id']}/attempts/{config['failed_attempt']}/jobs?per_page=100", request)
    failed_rows = failed_jobs.get("jobs")
    if (not isinstance(failed_rows, list) or failed_jobs.get("total_count") != len(failed_rows) or
            len([job for job in failed_rows if isinstance(job, dict) and
                 job.get("run_id") == int(config["failed_run_id"]) and
                 job.get("name") == config["release_job"] and job.get("status") == "completed" and
                 job.get("conclusion") in ("cancelled", "timed_out") and
                 job.get("runner_name")]) != 1):
        raise ValueError("native fixture interrupted release job is not observed")
    pull = _document(f"{api}/pulls/{config['pull_number']}", request)
    ci = _document(f"{api}/actions/runs/{config['ci_run_id']}", request)
    checks = _document(f"{api}/commits/{config['head']}/check-runs?per_page=100", request)
    deployed = _document(f"{api}/actions/runs/{config['release_run_id']}", request)
    jobs = _document(f"{api}/actions/runs/{config['release_run_id']}/attempts/{config['release_attempt']}/jobs?per_page=100", request)
    if (not _instant(ci.get("created_at")) < _instant(ci.get("run_started_at")) <
            _instant(pull.get("merged_at")) <= _instant(merge["created_at"]) or
            not _instant(repair["created_at"]) <= _instant(merge["created_at"]) <
            _instant(release["created_at"]) or
            not _provider_follows_action(release["created_at"], deployed.get("created_at")) or
            not _instant(deployed.get("created_at")) < _instant(deployed.get("updated_at")) <=
            _instant(correlated["created_at"])):
        raise ValueError("native fixture repair or release timeline is disconnected")
    if (pull.get("number") != config["pull_number"] or pull.get("merged_at") is None or
            pull.get("merge_commit_sha") != config["merge_sha"] or
            not isinstance(pull.get("head"), dict) or pull["head"].get("sha") != config["head"] or
            not isinstance(pull["head"].get("repo"), dict) or
            pull["head"]["repo"].get("id") != int(config["repository_id"]) or
            not isinstance(pull.get("base"), dict) or pull["base"].get("ref") != "main" or
            not isinstance(pull["base"].get("repo"), dict) or
            pull["base"]["repo"].get("id") != int(config["repository_id"]) or
            ci.get("id") != int(config["ci_run_id"]) or ci.get("run_attempt") != config["ci_attempt"] or
            ci.get("head_sha") != config["head"] or ci.get("conclusion") != "success" or
            not _instant(ci.get("created_at")) < _instant(ci.get("run_started_at")) < _instant(pull["merged_at"]) or
            deployed.get("id") != int(config["release_run_id"]) or deployed.get("run_attempt") != config["release_attempt"] or
            deployed.get("head_sha") != config["release_dispatch_revision"] or
            deployed.get("status") != "completed" or deployed.get("conclusion") != "success" or
            deployed.get("display_title") != "ADP deployment " + config["invocation_id"] or
            str(deployed.get("path", "")).split("@", 1)[0] not in (
                f".github/workflows/{config['release_workflow']}",
                f"{source_reader.REPOSITORY}/.github/workflows/{config['release_workflow']}") or
            any(not isinstance(run.get("repository"), dict) or run["repository"].get("id") != int(config["repository_id"])
                for run in (ci, deployed)) or
            not isinstance(jobs.get("jobs"), list) or jobs.get("total_count") != len(jobs["jobs"]) or
            not any(job.get("run_id") == int(config["release_run_id"]) and job.get("name") == config["release_job"] and
                    job.get("status") == "completed" and job.get("conclusion") == "success" and
                    job.get("runner_name") for job in jobs["jobs"] if isinstance(job, dict))):
        raise ValueError("native fixture provider repair or release provenance differs")
    rows = checks.get("check_runs")
    if not isinstance(rows, list) or checks.get("total_count") != len(rows):
        raise ValueError("native fixture CI inventory is incomplete")
    for name in config["required_checks"]:
        matching = [check for check in rows if isinstance(check, dict) and check.get("name") == name]
        if (len(matching) != 1 or matching[0].get("head_sha") != config["head"] or
                matching[0].get("conclusion") != "success" or matching[0].get("status") != "completed" or
                not re.fullmatch(r"[1-9][0-9]*", str(matching[0].get("id", ""))) or
                not _instant(ci.get("run_started_at")) <= _instant(matching[0].get("started_at")) <
                _instant(matching[0].get("completed_at")) <= _instant(pull["merged_at"]) or
                urlsplit(str(matching[0].get("details_url", ""))).scheme != "https" or
                urlsplit(str(matching[0].get("details_url", ""))).netloc != "github.com" or
                not re.fullmatch(f"/{source_reader.REPOSITORY}/actions/runs/{config['ci_run_id']}/job/[1-9][0-9]*",
                                 urlsplit(str(matching[0].get("details_url", ""))).path)):
            raise ValueError("native fixture required checks are missing or uncorrelated")
    return {"scope": "independent-native-fixture-repair-observation",
            "campaign_run_id": config["campaign_run_id"], "campaign_run_attempt": config["campaign_run_attempt"],
            "source_revision": config["source_revision"], "definition_revision": config["definition_revision"],
            "gateway_sha256": gateway_digest,
            "flow_id_sha256": hashlib.sha256(config["flow_id"].encode()).hexdigest(),
            "invocation_sha256": hashlib.sha256(config["invocation_id"].encode()).hexdigest(),
            "merge_sha": config["merge_sha"],
            "worker_report_sha256": evidence["continuation"]["worker_report_sha256"],
            "worker_exit_sha256": evidence["worker_exit"]["exit_sha256"],
            "credential_epoch": evidence["credential_renewal"]["credential_epoch"],
            "rotation_sha256": evidence["credential_renewal"]["rotation_sha256"],
            "failed_workflow_run_sha256": hashlib.sha256(config["failed_run_id"].encode()).hexdigest(),
            "successor_node_sha256": hashlib.sha256(config["successor_node_id"].encode()).hexdigest()}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the pinned native recovery fixture before timed collection")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--fixture-config", type=Path, required=True)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        from provider_profile_source import private_json

        operation = preflight(private_json(args.config), private_json(args.manifest), private_json(args.fixture_config))
        if not args.preflight:
            if args.output is None:
                raise ValueError("native fixture observation output is required")
            result = observe(operation)
            with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
                json.dump(result, output, sort_keys=True)
    except (OSError, ValueError, KeyError, TypeError):
        print("FAIL native fixture: protected inputs or independent recovery are unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
