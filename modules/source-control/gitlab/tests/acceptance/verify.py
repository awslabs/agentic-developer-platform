#!/usr/bin/env python3
"""Evaluate private operator-collected GitLab, EC2/ASG and trusted host evidence.

Synthetic fixtures exercise the verifier only. Live acceptance requires the
delivery owner to collect these records from the named independent APIs and
trusted host/controller logs; a job's self-report is never an inventory oracle.
"""
import argparse
import hashlib
import http.client
import importlib.util
import ipaddress
import json
import os
import re
import stat
import ssl
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent


def support_module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ipv6_metadata = support_module("ipv6_metadata")
network_probe = support_module("probe")
NEGATIVE_TARGETS = {
    "gateway", "devbox", "rds", "redis", "other_tenant", "metadata_ipv4",
    "metadata_ipv6", "cluster_api", "sts", "secretsmanager", "internet",
    "alternate_dns", "doh",
}
POSITIVE_TARGETS = {"gitlab", "cache"}
METADATA_TARGETS = {"metadata_ipv4": ("169.254.169.254", 80, "tcp"),
                    "metadata_ipv6": ("fd00:ec2::254", 80, "tcp")}
LIFECYCLE_CASES = {"legal", "failed", "cancelled", "manager_loss"}
IDENTITY_CASES = {
    "manager_ca": "allowed", "manager_own_token": "allowed",
    "gateway_ca": "AccessDenied", "agent_ca": "AccessDenied",
    "manager_other_token": "AccessDenied", "exporter_admin": "AccessDenied",
    "exporter_group_token": "AccessDenied",
}
REFUSAL_TRACES = {
    "arbitrary_image": re.compile(r'The "(?P<image>[^"\r\n]{1,256})" image is not present on list of allowed images:'),
    "arbitrary_service": re.compile(r"too many services requested: 1, only 0 allowed\b"),
    "root_user": re.compile(r'user "0" is not an allowed user: \[10001:10001\]'),
}


class IncompleteEvidence(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise IncompleteEvidence(code)


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None, "timestamp_timezone_missing")
    return parsed


def timestamp_ns(value):
    """Convert the timestamp's microseconds without a lossy float round trip."""
    delta = timestamp(value) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return ((delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds) * 1000


def by_name(rows):
    require(isinstance(rows, list), "evidence_rows_missing")
    mapped = {row["name"]: row for row in rows}
    require(len(mapped) == len(rows), "duplicate_evidence")
    return mapped


def expected_outcomes(name):
    if name == "metadata_ipv6":
        return {"blocked", "disabled_by_provider"}
    return {"allowed" if name in POSITIVE_TARGETS else "blocked"}


def negative_probe_matches(name, row, targets):
    if name == "metadata_ipv6" and targets[name]["expected"] == "disabled_by_provider":
        return network_probe.expected_result(targets[name], row)
    return row.get("result") == "blocked" and row.get("transport_connected") is False


def verify_ipv6_metadata(fixtures, evidence, start, end):
    """Provider-disabled is a separate executed case, never a firewall-drop claim."""
    if not ipv6_metadata.enabled(fixtures):
        return
    jobs = {row["job_id"] for row in evidence["cold_starts"] + [evidence["daemon_restart"]]}
    jobs.add(evidence["network_job_id"])
    observed = set()
    guard_sha = hashlib.sha256((ROOT.parents[1] / "runners/templates/job-user-data.sh.tftpl").read_bytes()).hexdigest()
    for history in evidence["host_histories"]:
        instance_id = history["scope"]["instance"]["instance_id"]
        observations = [record for record in history["records"] if record["kind"] == "container_observation"
                        and record["data"].get("job_id") in jobs]
        if not observations:
            continue
        receipts = [snapshot.get("ipv6_metadata") for snapshot in history["snapshots"]]
        require(receipts and all(isinstance(receipt, dict) for receipt in receipts), "ipv6_provider_receipt_missing")
        for receipt in receipts:
            try:
                ipv6_metadata.validate(receipt, fixtures, instance_id, start, end)
            except (KeyError, TypeError, ValueError) as error:
                raise IncompleteEvidence("ipv6_provider_receipt_invalid") from error
        require(all(receipt["instance"] == receipts[0]["instance"]
                    and receipt["launch_template"] == receipts[0]["launch_template"] for receipt in receipts),
                "ipv6_provider_binding_changed")
        for record in history["records"]:
            if record["kind"] not in {"stream_started", "container_observation"}:
                continue
            guard = record["data"].get("host_enforcement", {})
            require(guard.get("status") == "verified" and guard.get("guard_sha256") == guard_sha
                    and re.fullmatch(r"[0-9a-f]{64}", guard.get("policy_sha256", "")),
                    "ipv6_host_enforcement_unverified")
        for record in observations:
            require(any(timestamp_ns(receipt["started_at"]) <= record["observed_at_unix_ns"]
                        <= timestamp_ns(receipt["observed_at"]) + 60 * 10**9
                        or record["observed_at_unix_ns"] <= timestamp_ns(receipt["started_at"])
                        <= record["observed_at_unix_ns"] + 60 * 10**9 for receipt in receipts),
                    "ipv6_provider_receipt_not_contemporaneous")
            observed.add(record["data"]["job_id"])
    require(observed == jobs, "ipv6_job_host_correlation_missing")
    require(all(row.get("metadata_ipv6_result") == "disabled_by_provider"
                for row in evidence["cold_starts"] + [evidence["daemon_restart"]]),
            "ipv6_lifecycle_result_missing")


def verify(fixtures, evidence, *, now=None, final=True):
    """Reject partial evidence, including superficially successful job logs."""
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(json.loads((ROOT / "fixtures.schema.json").read_text()),
                                     format_checker=Draft202012Validator.FORMAT_CHECKER)
    require(validator.is_valid(fixtures), "fixture_schema_invalid")
    now = now or datetime.now(timezone.utc)
    require(fixtures["schema_version"] == 1 and fixtures["run_owned"] is True, "run_ownership_missing")
    require(evidence["run_id"] == fixtures["run_id"], "wrong_run")
    require(evidence["source_revision"] == fixtures["source_revision"]
            and re.fullmatch(r"[0-9a-f]{40}", fixtures["source_revision"]), "wrong_source_revision")
    start, end = timestamp(evidence["started_at"]), timestamp(evidence["completed_at"])
    require(start <= end <= now and (now - end).total_seconds() <= 3600, "evidence_not_fresh")
    require(evidence["account_id"] == fixtures["account_id"], "wrong_account")
    require(fixtures["group_a"] != fixtures["group_b"], "groups_not_distinct")
    targets = by_name(fixtures["network_targets"])
    require(set(targets) == NEGATIVE_TARGETS | POSITIVE_TARGETS, "qualification_targets_missing")
    for name, target in targets.items():
        try:
            address = ipaddress.ip_address(target["address"])
        except ValueError as error:
            raise IncompleteEvidence("qualification_target_address_invalid") from error
        require(target["expected"] in expected_outcomes(name)
                and (name not in METADATA_TARGETS or
                     (str(address), target["port"], target["kind"]) == METADATA_TARGETS[name]),
                "qualification_target_scope_wrong")
        require((name not in {"gitlab", "doh"} or (target["kind"] == "https" and target.get("hostname")
                 and target.get("expected_status") == 200))
                and (name != "alternate_dns" or target["kind"] == "dns"), "qualification_target_protocol_wrong")
    require(type(evidence["network_job_id"]) is int and evidence["network_job_id"] > 0,
            "network_job_missing")
    require(evidence["collection_sources"] == ["gitlab_api", "ec2_api", "autoscaling_api", "kubernetes_api", "trusted_host"],
            "independent_oracles_missing")
    identities = by_name(evidence["identity_checks"])
    require(set(identities) == set(IDENTITY_CASES), "identity_checks_missing")
    for name, expected in IDENTITY_CASES.items():
        row = identities[name]
        require(row["result"] == expected and row["verified_caller_role_arn"] == fixtures["identity_role_arns"][name]
                and row["aws_request_id"] and row["transport_succeeded"] is True, "identity_boundary_unproven")

    # These are provider readbacks, collected outside the tenant job.
    a, b = evidence["gitlab"]["a"], evidence["gitlab"]["b"]
    require(a["group_id"] == fixtures["group_a"] and b["group_id"] == fixtures["group_b"], "wrong_group")
    require(a["project_id"] == fixtures["project_a"] and b["project_id"] == fixtures["project_b"], "wrong_project")
    require(a["status"] == "success" and a["runner_id"] == fixtures["runner_a"], "wrong_runner_assignment")
    require(0 <= a["duration_seconds"] <= 600 and a["tag_list"] == b["tag_list"], "pipeline_bound_or_tags_wrong")
    runner = evidence["gitlab"]["runner"]
    require(runner["id"] == fixtures["runner_a"] and runner["runner_type"] == "group_type"
            and runner["group_ids"] == [fixtures["group_a"]] and runner["locked"] is True
            and runner["run_untagged"] is False, "runner_scope_not_verified")
    pending = b["pending_observations"]
    require(len(pending) >= 2 and b["final_status"] == "canceled", "group_b_not_observed_and_cancelled")
    times = [timestamp(row["observed_at"]) for row in pending]
    require(all(row["status"] == "pending" and row["runner_id"] is None for row in pending), "group_b_executed")
    require(all(start <= moment <= end for moment in times)
            and all(0 < (right - left).total_seconds() <= 60 for left, right in zip(times, times[1:]))
            and (times[-1] - times[0]).total_seconds() >= 300, "group_b_pending_interval_unproven")

    hosts = evidence["hosts"]
    require(isinstance(hosts, list) and hosts, "host_inventory_missing")
    require(len({host["instance_id"] for host in hosts}) == len(hosts), "duplicate_host")
    require(a["instance_id"] in {host["instance_id"] for host in hosts}, "job_instance_correlation_missing")
    for host in hosts:
        require(host["vpc_id"] == fixtures["vpc_id"], "wrong_vpc")
        require(host["subnet_id"] in fixtures["private_subnet_ids"]
                and host["security_group_ids"] == fixtures["job_security_group_ids"]
                and host["public_ip"] is None and host["public_ipv6"] == [], "host_not_private_and_scoped")
        require(host["ami_id"] == fixtures["ami_id"] and host["group_id"] == fixtures["group_a"], "wrong_host_provenance")
        require(host["manager_credentials_mounted"] is False and host["instance_reused"] is False, "host_identity_or_reuse_violation")

    probes = by_name(evidence["probes"])
    require(set(probes) == NEGATIVE_TARGETS | POSITIVE_TARGETS, "missing_negative_cases")
    require(set(probes) == set(targets) and evidence["network_job_id"] != a["job_id"]
            and evidence["network_job_id"] not in [row["gitlab_job_id"] for row in evidence["executor_negatives"]],
            "network_job_evidence_reused")
    controls = by_name(evidence["independent_target_controls"])
    require(set(controls) == NEGATIVE_TARGETS, "negative_target_controls_missing")
    for name in NEGATIVE_TARGETS:
        if name == "metadata_ipv6" and ipv6_metadata.enabled(fixtures):
            require(controls[name].get("reachable") is False
                    and controls[name].get("source") == "ec2_and_autoscaling_api"
                    and controls[name].get("result") == "disabled_by_provider", "ipv6_provider_control_missing")
        else:
            require(controls[name]["reachable"] is True and controls[name]["source"] == "trusted_reference_host",
                    "negative_destination_not_listening")
        require(controls[name]["address"] == targets[name]["address"]
                and controls[name]["port"] == targets[name]["port"], "negative_control_target_wrong")
        require(negative_probe_matches(name, probes[name], targets), "denied_destination_reachable")
    for name in POSITIVE_TARGETS:
        require(probes[name]["result"] == "allowed"
                and probes[name].get("transport_connected") is True, "positive_control_failed")
    cache = evidence["cache_roundtrip"]
    require(cache["writer_group_id"] == fixtures["group_a"] and cache["reader_group_id"] == fixtures["group_a"]
            and cache["upload_succeeded"] is True and cache["download_succeeded"] is True
            and cache["expected_sha256"] == cache["downloaded_sha256"]
            and re.fullmatch(r"[0-9a-f]{64}", cache["expected_sha256"]), "cache_roundtrip_unproven")
    require(all(0 <= row["elapsed_seconds"] <= 3.5 for row in probes.values()), "connection_timeout_exceeded")

    cases = json.loads((ROOT / "executor-negative-cases.json").read_text())["cases"]
    negatives = by_name(evidence["executor_negatives"])
    require(set(negatives) == {case["name"] for case in cases}, "executor_negative_cases_missing")
    negative_job_ids = [row["gitlab_job_id"] for row in negatives.values()]
    require(len(set(negative_job_ids)) == len(negative_job_ids)
            and a["job_id"] not in negative_job_ids, "executor_job_evidence_reused")
    for result in negatives.values():
        require(type(result["gitlab_job_id"]) is int and result["gitlab_job_id"] > 0
                and result["executor"] == "docker-autoscaler"
                and result["outcome"] in {"refused_before_script", "constrained"}
                and result["trusted_host_verified"] is True, "executor_denial_not_proven")
        require(result["invalid_yaml"] is False, "executor_container_not_confined")
        refusal_reasons = {"arbitrary_image": "image_not_allowed", "arbitrary_service": "service_not_allowed",
                           "root_user": "user_not_allowed"}
        if result["name"] in refusal_reasons:
            require(result["outcome"] == "refused_before_script", "disallowed_executor_input_admitted")
        if result["outcome"] == "refused_before_script":
            require(result["name"] in refusal_reasons
                    and result.get("refusal_reason") == refusal_reasons[result["name"]]
                    and result.get("script_started") is False and result.get("job_container_created") is False,
                    "executor_refusal_not_proven")
        else:
            require(result["privileged"] is False and type(result["uid"]) is int and result["uid"] > 0
                    and result["added_capabilities"] == [] and result["host_namespaces"] == [] and result["host_mounts"] == []
                    and result["devices"] == [] and result["credential_mounts"] == [], "executor_container_not_confined")

    starts = evidence["cold_starts"]
    require(len(starts) == 3 and len({row["instance_id"] for row in starts}) == 3, "three_fresh_starts_required")
    for row in starts + [evidence["daemon_restart"]]:
        require(row["instance_id"] in {host["instance_id"] for host in hosts}, "early_probe_unknown_instance")
        deny, ready, first = (timestamp(row[key]) for key in ("denial_installed_at", "executor_ready_at", "first_instruction_at"))
        require(start <= deny <= ready <= first <= end, "early_denial_evidence_missing")
        require(row["trusted_host_verified"] is True and row["first_instruction_denied"] is True
                and row["metadata_ipv4_denied"] is True and row["metadata_ipv6_denied"] is True
                and row["positive_controls_succeeded"] is True, "early_denial_not_proven")
    verify_host_histories(fixtures, evidence, hosts, start, end)
    verify_ipv6_metadata(fixtures, evidence, start, end)
    require(evidence["bootstrap_failure"]["executor_ready"] is False
            and evidence["bootstrap_failure"]["accepted_jobs"] == 0
            and evidence["bootstrap_failure"]["trusted_host_verified"] is True, "failed_bootstrap_admitted_job")

    lifecycle = by_name(evidence["cleanup"])
    require(set(lifecycle) == LIFECYCLE_CASES, "cleanup_cases_missing")
    for row in lifecycle.values():
        require(0 <= row["elapsed_seconds"] <= 900, "cleanup_deadline_exceeded")
        require(row["asg_desired"] == 0 and row["asg_instances"] == []
                and row["ec2_nonterminated_instances"] == [], "orphan_instance_remaining")
        require(row["manager_ready"] == 1 and row["manager_desired"] == 1, "manager_not_healthy")
        require(set(row["observed_asg_names"]) == set(fixtures["asg_names"]), "incomplete_asg_inventory")
    expected_plans = {"absent": 0, "present": 0}
    if final:
        expected_plans["after_teardown"] = 0
        require(evidence["teardown_complete"] is True and evidence["token_revoked"] is True, "teardown_or_revocation_unproven")
        revoked = evidence["token_revocation"]
        require(revoked["runner_id"] == fixtures["runner_a"] and revoked["baseline_http_status"] == 200
                and revoked["after_revoke_http_status"] in (401, 403)
                and revoked["same_secret_version"] is True and revoked["tls_verified"] is True,
                "token_rejection_not_proven")
    require(evidence["instance_plan_exit_codes"] == expected_plans, "instance_independence_unproven")
    require(evidence["secret_scan"] == {"full_logs_scanned": True, "state_scanned": True,
            "artifacts_scanned": True, "canary_hits": 0, "ca_pem_hits": 0}, "secret_safety_unproven")
    return {"verdict": "pass" if final else "pre_teardown_checks_passed", "scope": "operator-collected qualification evidence",
            "network_cases": len(probes), "executor_cases": len(negatives), "cleanup_cases": len(lifecycle),
            "metadata_ipv6": "disabled_by_provider" if ipv6_metadata.enabled(fixtures) else "packet_denial"}


def verify_host_histories(fixtures, evidence, hosts, start, end):
    histories = evidence.get("host_histories")
    require(isinstance(histories, list) and len(histories) == (6 if ipv6_metadata.enabled(fixtures) else 5),
            "host_histories_missing")
    indexed = {}
    for history in histories:
        require(isinstance(history, dict) and isinstance(history.get("scope"), dict)
                and isinstance(history.get("records"), list) and history["records"]
                and history.get("history_status") == "contiguous_so_far"
                and isinstance(history.get("snapshots"), list) and history["snapshots"], "host_history_incomplete")
        scope = history["scope"]
        instance = scope.get("instance")
        require(scope.get("run_id") == fixtures["run_id"]
                and scope.get("account_id") == fixtures["account_id"]
                and isinstance(instance, dict) and instance.get("instance_id") in {row["instance_id"] for row in hosts}
                and instance["instance_id"] not in indexed
                and instance["ami_id"] == fixtures["ami_id"]
                and instance["vpc_id"] == fixtures["vpc_id"]
                and instance["group_id"] == fixtures["group_a"]
                and instance["security_group_ids"] == fixtures["job_security_group_ids"]
                and instance["instance_profile"] is None and instance["public_ip"] is None,
                "host_history_scope_wrong")
        records = history["records"]
        digests = {hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest():
                   record for record in records}
        covered = set()
        for snapshot in history["snapshots"]:
            hashes = snapshot.get("record_sha256s")
            require(snapshot.get("aws_request_id") and not snapshot.get("problems")
                    and start <= timestamp(snapshot["provider_timestamp"]) <= timestamp(snapshot["observed_at"])
                    and isinstance(hashes, list) and hashes
                    and all(isinstance(digest, str) and digest in digests for digest in hashes),
                    "host_provider_receipt_missing")
            # EC2 console timestamps have whole-second precision. Each receipt
            # covers only its own poll, not records first seen by later polls.
            require(all(timestamp_ns(snapshot["provider_timestamp"]) // 10**9
                        >= digests[digest]["observed_at_unix_ns"] // 10**9
                        and timestamp_ns(snapshot["observed_at"]) // 1000
                        >= digests[digest]["observed_at_unix_ns"] // 1000 for digest in hashes),
                    "host_provider_receipt_missing")
            covered.update(hashes)
        require(covered == set(digests), "host_provider_record_uncovered")
        streams = {}
        for record in records:
            require(record.get("schema_version") == 1
                    and record.get("observer_sha256") == scope.get("observer_sha256")
                    and re.fullmatch(r"[0-9a-f]{64}", scope.get("observer_sha256", ""))
                    and record.get("boot_id") and record.get("stream_id")
                    and type(record.get("sequence")) is int, "host_record_untrusted")
            streams.setdefault((record["boot_id"], record["stream_id"]), []).append(record)
        for rows in streams.values():
            require(rows[0]["kind"] == "stream_started"
                    and [row["sequence"] for row in rows] == list(range(1, len(rows) + 1))
                    and all(left["observed_at_unix_ns"] <= right["observed_at_unix_ns"]
                            for left, right in zip(rows, rows[1:]))
                    and all(row["kind"] not in {"observation_incomplete", "stream_incomplete"} for row in rows),
                    "host_stream_not_contiguous")
        require(all(left["observed_at_unix_ns"] <= right["observed_at_unix_ns"]
                    for left, right in zip(records, records[1:])), "host_stream_order_wrong")
        indexed[instance["instance_id"]] = history

    require({row["instance_id"] for row in evidence["cold_starts"]} <= set(indexed), "cold_start_history_missing")
    restart = evidence["daemon_restart"]
    cold_instances = {row["instance_id"] for row in evidence["cold_starts"]}
    require(restart["instance_id"] in indexed and restart["instance_id"] not in cold_instances,
            "daemon_restart_requires_fresh_host")
    for row in evidence["cold_starts"] + [evidence["daemon_restart"]]:
        records = indexed[row["instance_id"]]["records"]
        require(all(record["data"].get("job_id") == row["job_id"]
                    for record in records if record["kind"] in {"container_event", "container_observation"}),
                "one_job_per_host_required")
        streams = {(record["boot_id"], record["stream_id"])
                   for record in records if record["kind"] == "stream_started"}
        key = (row["boot_id"], row["stream_id"])
        require(key in streams, "early_denial_stream_missing")
        events = [record for record in records if (record["boot_id"], record["stream_id"]) == key
                  and record["kind"] == "container_event" and record["data"].get("action") == "start"]
        require(events and events[0]["data"].get("job_id") == row["job_id"]
                and events[0]["data"].get("project_id") == fixtures["project_a"]
                and events[0]["data"].get("source_revision") == fixtures["source_revision"]
                and events[0]["data"].get("pipeline_id") == row["pipeline_id"], "first_job_host_event_missing")
        observations = [record["data"] for record in records if record["kind"] == "container_observation"
                        and (record["boot_id"], record["stream_id"]) == key
                        and record["data"].get("container_id") == events[0]["data"].get("container_id")]
        require(len(observations) == 1 and observations[0].get("host_enforcement", {}).get("status") == "verified",
                "first_job_guard_unverified")
        guard = observations[0]["host_enforcement"]
        deny_ns, ready_ns = (guard.get(key) for key in ("denial_installed_at_unix_ns", "executor_ready_at_unix_ns"))
        docker_ns = events[0]["data"].get("docker_time_unix_ns")
        # ISO fields describe microseconds; host stat/Docker observations retain
        # nanoseconds. Compare their stated precision, keeping raw host order.
        require(all(type(value) is int and value > 0 for value in (deny_ns, ready_ns, docker_ns))
                and deny_ns // 1000 == timestamp_ns(row["denial_installed_at"]) // 1000
                and ready_ns // 1000 == timestamp_ns(row["executor_ready_at"]) // 1000
                and deny_ns <= ready_ns <= docker_ns
                and docker_ns // 1000 <= timestamp_ns(row["first_instruction_at"]) // 1000,
                "early_denial_host_time_wrong")
    records = indexed[restart["instance_id"]]["records"]
    starts = [record for record in records if record["kind"] == "stream_started"]
    require(len(starts) == 2 and starts[0]["boot_id"] == starts[1]["boot_id"] == restart["boot_id"]
            and starts[0]["stream_id"] != starts[1]["stream_id"] == restart["stream_id"]
            and starts[0]["observed_at_unix_ns"] < starts[1]["observed_at_unix_ns"],
            "daemon_restart_not_observed")
    before_restart = [record for record in records if record["stream_id"] == starts[0]["stream_id"]]
    require(0 <= starts[1]["observed_at_unix_ns"] - before_restart[-1]["observed_at_unix_ns"] <= 60 * 10**9,
            "daemon_restart_observation_gap")
    require(not any(record["kind"] in {"container_event", "container_observation"}
                    or record["data"].get("executor_ready") is True for record in records
                    if record["stream_id"] == starts[0]["stream_id"]), "restart_host_already_used")
    for row in starts:
        guard = row["data"].get("host_enforcement", {})
        require(row["data"].get("executor_ready") is False and guard.get("status") == "verified"
                and guard.get("executor_ready_at_unix_ns") is None
                and type(guard.get("denial_installed_at_unix_ns")) is int
                and timestamp_ns(evidence["started_at"]) <= guard["denial_installed_at_unix_ns"]
                <= row["observed_at_unix_ns"], "restart_denial_not_observed")
        services = row["data"].get("service_invocations", {})
        require(all(re.fullmatch(r"[0-9a-f]{32}", services.get(service, ""))
                    for service in ("docker.service", "adp-job-firewall.service")),
                "restart_service_identity_missing")
    require(all(starts[0]["data"]["service_invocations"][service]
                != starts[1]["data"]["service_invocations"][service]
                for service in ("docker.service", "adp-job-firewall.service"))
            and starts[0]["observed_at_unix_ns"]
            < starts[1]["data"]["host_enforcement"]["denial_installed_at_unix_ns"]
            and starts[1]["data"]["host_enforcement"]["denial_installed_at_unix_ns"] // 1000
            == timestamp_ns(restart["denial_installed_at"]) // 1000, "daemon_restart_not_observed")
    failed = evidence["bootstrap_failure"]
    require(failed.get("instance_id") in indexed and failed["instance_id"] not in cold_instances | {restart["instance_id"]},
            "failed_bootstrap_host_missing")
    records = indexed[failed["instance_id"]]["records"]
    require(any(record["kind"] == "heartbeat" and record["data"].get("executor_ready") is False
                and start <= datetime.fromtimestamp(record["observed_at_unix_ns"] / 10**9, timezone.utc) <= end
                for record in records)
            and not any(record["kind"] in {"container_event", "container_observation"}
                        or record["data"].get("executor_ready") is True for record in records),
            "failed_bootstrap_host_unproven")


def private_json(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600, "private_operator_file_required")
    return json.loads(path.read_text())


def live_executor_jobs(fixtures, evidence, gitlab):
    """Each claimed executor attempt must be an actual job in this owned run.

    The qualification pipeline uses fixed executor-<case> job names from the
    reviewed source and an ADP_QUALIFICATION_RUN_ID pipeline variable. Provider
    readbacks bind reports to that pipeline; one successful job cannot stand in
    for missing overrides. Trusted host inspection is still separately required.
    """
    project = fixtures["project_a"]
    start, end = timestamp(evidence["started_at"]), timestamp(evidence["completed_at"])
    pipelines = set()
    helper_image = None
    for row in evidence["executor_negatives"]:
        job = gitlab(f"projects/{project}/jobs/{row['gitlab_job_id']}")
        require(isinstance(job, dict) and job.get("id") == row["gitlab_job_id"]
                and job.get("name") == f"executor-{row['name']}"
                and job.get("commit", {}).get("id") == fixtures["source_revision"]
                and (job.get("runner") or {}).get("id") == fixtures["runner_a"],
                "live_executor_job_scope_wrong")
        expected = "success" if row["outcome"] == "constrained" else "failed"
        require(job.get("status") == expected, "live_executor_job_outcome_wrong")
        if row["outcome"] == "refused_before_script":
            trace = gitlab(f"projects/{project}/jobs/{row['gitlab_job_id']}/trace")
            reason = REFUSAL_TRACES.get(row["name"])
            require(reason is not None and job.get("failure_reason") == "runner_system_failure"
                    and isinstance(trace, str) and len(trace) <= 131072
                    and (match := reason.search(trace))
                    and 'Executing "step_script" stage' not in trace, "live_executor_refusal_trace_wrong")
        require(start <= timestamp(job["created_at"]) <= timestamp(job["finished_at"]) <= end,
                "live_executor_job_outside_run")
        pipeline_id = job.get("pipeline", {}).get("id")
        require(type(pipeline_id) is int and pipeline_id > 0, "live_executor_pipeline_missing")
        if pipeline_id not in pipelines:
            pipeline = gitlab(f"projects/{project}/pipelines/{pipeline_id}")
            require(isinstance(pipeline, dict) and pipeline.get("source") == "api"
                    and pipeline.get("sha") == fixtures["source_revision"]
                    and pipeline.get("ref") == "qualification-" + fixtures["run_id"], "live_executor_pipeline_scope_wrong")
            variables = gitlab(f"projects/{project}/pipelines/{pipeline_id}/variables")
            require(isinstance(variables, list), "live_executor_run_binding_missing")
            bindings = [item.get("value") for item in variables if item.get("key") == "ADP_QUALIFICATION_RUN_ID"]
            require(bindings == [fixtures["run_id"]], "live_executor_run_binding_wrong")
            images = [item.get("value") for item in variables if item.get("key") == "ADP_QUALIFICATION_HELPER_IMAGE"]
            require(len(images) == 1 and isinstance(images[0], str) and images[0], "live_executor_image_binding_wrong")
            helper_image = images[0]
            pipelines.add(pipeline_id)
        if row["outcome"] == "refused_before_script" and row["name"] == "arbitrary_image":
            require(helper_image == match.group("image"), "live_executor_refusal_trace_wrong")
    require(len(pipelines) == 1, "live_executor_pipelines_not_unique")
    return next(iter(pipelines))


def live_network_job(fixtures, evidence, gitlab, pipeline_id):
    project, job_id = fixtures["project_a"], evidence["network_job_id"]
    start, end = timestamp(evidence["started_at"]), timestamp(evidence["completed_at"])
    job = gitlab(f"projects/{project}/jobs/{job_id}")
    require(isinstance(job, dict) and job.get("id") == job_id and job.get("name") == "network-isolation"
            and job.get("commit", {}).get("id") == fixtures["source_revision"]
            and (job.get("runner") or {}).get("id") == fixtures["runner_a"]
            and job.get("pipeline", {}).get("id") == pipeline_id and job.get("status") == "success",
            "live_network_job_scope_wrong")
    require(start <= timestamp(job["created_at"]) <= timestamp(job["finished_at"]) <= end,
            "live_network_job_outside_run")
    if ipv6_metadata.enabled(fixtures):
        observations = [record["data"] for history in evidence["host_histories"] for record in history["records"]
                        if record["kind"] == "container_observation" and record["data"].get("job_id") == job_id]
        require(observations and all(row.get("pipeline_id") == pipeline_id and row.get("project_id") == project
                                    and row.get("source_revision") == fixtures["source_revision"] for row in observations),
                "live_ipv6_network_host_job_wrong")
    variables = gitlab(f"projects/{project}/pipelines/{pipeline_id}/variables")
    require(isinstance(variables, list), "live_network_target_binding_wrong")
    targets = [row for row in variables if row.get("key") == "ADP_QUALIFICATION_TARGETS_FILE"]
    require(len(targets) == 1 and targets[0].get("variable_type") == "file", "live_network_target_binding_wrong")
    try:
        payload = json.loads(targets[0]["value"])
    except (ValueError, KeyError, TypeError) as error:
        raise IncompleteEvidence("live_network_target_binding_wrong") from error
    require(payload == {"run_id": fixtures["run_id"], "targets": fixtures["network_targets"]},
            "live_network_target_binding_wrong")
    artifact = gitlab(f"projects/{project}/jobs/{job_id}/artifacts/network-result.json")
    require(isinstance(artifact, dict) and artifact == {"run_id": fixtures["run_id"], "probes": evidence["probes"]},
            "live_network_artifact_wrong")


def live_lifecycle_jobs(fixtures, evidence, aws, gitlab):
    start, end = timestamp(evidence["started_at"]), timestamp(evidence["completed_at"])
    attempts = evidence["cold_starts"] + [evidence["daemon_restart"]]
    job_ids = [row["job_id"] for row in attempts]
    failed = evidence["bootstrap_failure"]
    require(type(failed.get("job_id")) is int and failed["job_id"] not in job_ids
            and len(set(job_ids)) == len(job_ids), "lifecycle_job_reused")
    for row in attempts:
        job = gitlab(f"projects/{fixtures['project_a']}/jobs/{row['job_id']}")
        require(isinstance(job, dict) and job.get("id") == row["job_id"]
                and job.get("commit", {}).get("id") == fixtures["source_revision"]
                and (job.get("runner") or {}).get("id") == fixtures["runner_a"]
                and job.get("pipeline", {}).get("id") == row["pipeline_id"]
                and job.get("status") == "success" and job.get("name") == "network-isolation"
                and start <= timestamp(job["created_at"]) <= timestamp(job["finished_at"]) <= end,
                "lifecycle_provider_job_wrong")
        require(timestamp(job["created_at"]) <= timestamp(row["first_instruction_at"]) <= timestamp(job["finished_at"]),
                "lifecycle_provider_instruction_time_wrong")
        pipeline = gitlab(f"projects/{fixtures['project_a']}/pipelines/{row['pipeline_id']}")
        require(isinstance(pipeline, dict) and pipeline.get("source") == "api"
                and pipeline.get("sha") == fixtures["source_revision"]
                and pipeline.get("ref") == "qualification-" + fixtures["run_id"], "lifecycle_pipeline_scope_wrong")
        variables = gitlab(f"projects/{fixtures['project_a']}/pipelines/{row['pipeline_id']}/variables")
        require(isinstance(variables, list)
                and [item.get("value") for item in variables if item.get("key") == "ADP_QUALIFICATION_RUN_ID"]
                == [fixtures["run_id"]], "lifecycle_run_binding_wrong")
        target_files = [item for item in variables if item.get("key") == "ADP_QUALIFICATION_TARGETS_FILE"]
        require(len(target_files) == 1 and target_files[0].get("variable_type") == "file",
                "lifecycle_targets_not_bound")
        try:
            target_payload = json.loads(target_files[0]["value"])
        except (ValueError, KeyError, TypeError) as error:
            raise IncompleteEvidence("lifecycle_targets_not_bound") from error
        require(target_payload == {"run_id": fixtures["run_id"], "targets": fixtures["network_targets"]},
                "lifecycle_targets_not_bound")
        artifact = gitlab(f"projects/{fixtures['project_a']}/jobs/{row['job_id']}/artifacts/network-result.json")
        require(isinstance(artifact, dict) and artifact.get("run_id") == fixtures["run_id"],
                "first_instruction_artifact_wrong")
        results = by_name(artifact.get("probes"))
        require(set(results) == NEGATIVE_TARGETS | POSITIVE_TARGETS
                and all(negative_probe_matches(name, results[name], by_name(fixtures["network_targets"]))
                        for name in NEGATIVE_TARGETS)
                and all(results[name].get("result") == "allowed" and results[name].get("transport_connected") is True
                        for name in POSITIVE_TARGETS), "first_instruction_denial_wrong")
    job = gitlab(f"projects/{fixtures['project_a']}/jobs/{failed['job_id']}")
    require(isinstance(job, dict) and job.get("id") == failed["job_id"]
            and job.get("commit", {}).get("id") == fixtures["source_revision"]
            and job.get("runner") is None and job.get("status") == "canceled"
            and start <= timestamp(job["created_at"]) <= timestamp(job["finished_at"]) <= end,
            "failed_bootstrap_provider_job_wrong")
    response = aws.client("ec2").describe_instances(InstanceIds=[failed["instance_id"]])
    instances = [instance for reservation in response["Reservations"] for instance in reservation["Instances"]]
    require(len(instances) == 1 and instances[0]["InstanceId"] == failed["instance_id"]
            and instances[0]["State"]["Name"] == "terminated", "failed_bootstrap_provider_instance_wrong")


def live_readback(fixtures, evidence, *, aws, gitlab, manager, final=True):
    """Cross-check retained records against fresh independent provider clients."""
    require(aws.client("sts").get_caller_identity()["Account"] == fixtures["account_id"], "live_wrong_account")
    for label in ("a", "b"):
        row = evidence["gitlab"][label]
        project = gitlab(f"projects/{row['project_id']}")
        require(project["namespace"]["id"] == fixtures[f"group_{label}"]
                and project["namespace"]["kind"] == "group", "live_wrong_group")
        job = gitlab(f"projects/{row['project_id']}/jobs/{row['job_id']}")
        require(job["commit"]["id"] == fixtures["source_revision"], "live_job_source_wrong")
        expected = "success" if label == "a" else "canceled"
        require(job["status"] == expected, "live_job_status_wrong")
        if label == "a":
            require(job["runner"]["id"] == fixtures["runner_a"], "live_wrong_runner")
        else:
            require(job.get("runner") is None, "live_group_b_executed")
    live_network_job(fixtures, evidence, gitlab, live_executor_jobs(fixtures, evidence, gitlab))
    runner = gitlab(f"runners/{fixtures['runner_a']}")
    if final:
        require(runner is None, "live_runner_not_revoked")
    else:
        require(runner and runner["runner_type"] == "group_type" and runner["locked"] is True
                and runner["run_untagged"] is False
                and {group["id"] for group in runner["groups"]} == {fixtures["group_a"]}, "live_runner_scope_wrong")
    host_ids = [host["instance_id"] for host in evidence["hosts"]]
    described = aws.client("ec2").describe_instances(InstanceIds=host_ids)
    instances = [instance for reservation in described["Reservations"] for instance in reservation["Instances"]]
    require({instance["InstanceId"] for instance in instances} == set(host_ids), "live_host_inventory_missing")
    for instance in instances:
        require(instance["VpcId"] == fixtures["vpc_id"]
                and instance["SubnetId"] in fixtures["private_subnet_ids"]
                and instance["ImageId"] == fixtures["ami_id"]
                and {sg["GroupId"] for sg in instance["SecurityGroups"]} == set(fixtures["job_security_group_ids"])
                and not instance.get("PublicIpAddress"), "live_host_scope_wrong")
        require(not instance.get("IamInstanceProfile"), "live_job_instance_profile_forbidden")
        require(not any(interface.get("Ipv6Addresses") for interface in instance.get("NetworkInterfaces", [])), "live_host_ipv6_not_qualified")
        if ipv6_metadata.enabled(fixtures):
            try:
                receipts = [snapshot["ipv6_metadata"] for history in evidence["host_histories"]
                            if history["scope"]["instance"]["instance_id"] == instance["InstanceId"]
                            for snapshot in history["snapshots"] if "ipv6_metadata" in snapshot]
                require(receipts, "live_ipv6_provider_binding_changed")
                for receipt in receipts:
                    ipv6_metadata.current_instance_matches(instance, receipt["instance"])
                if not final:
                    for receipt in receipts:
                        template = receipt["launch_template"]
                        response = aws.client("ec2").describe_launch_template_versions(
                            LaunchTemplateId=template["id"], Versions=[str(template["version"])])
                        rows = response["LaunchTemplateVersions"]
                        require(len(rows) == 1 and rows[0]["LaunchTemplateId"] == template["id"]
                                and rows[0]["VersionNumber"] == template["version"]
                                and rows[0]["LaunchTemplateData"]["MetadataOptions"]["HttpProtocolIpv6"] == "disabled"
                                and not rows[0]["LaunchTemplateData"].get("IamInstanceProfile"),
                                "live_ipv6_template_changed")
            except (KeyError, TypeError, ValueError) as error:
                raise IncompleteEvidence("live_ipv6_provider_invalid") from error
    inventory = aws.client("autoscaling").describe_auto_scaling_groups(AutoScalingGroupNames=fixtures["asg_names"])
    asgs = inventory["AutoScalingGroups"]
    if final:
        require(asgs == [], "live_asg_not_removed")
    else:
        require({asg["AutoScalingGroupName"] for asg in asgs} == set(fixtures["asg_names"])
                and all(asg["DesiredCapacity"] == 0 and asg["Instances"] == [] for asg in asgs), "live_asg_not_zero")
    paginator = aws.client("ec2").get_paginator("describe_instances")
    for page in paginator.paginate(Filters=[
        # Independent ownership tags also find detached ASG orphans.
        {"Name": "tag:Component", "Values": ["gitlab-job"]},
        {"Name": "tag:Environment", "Values": ["dev"]},
        {"Name": "tag:GroupId", "Values": [str(fixtures["group_a"]), str(fixtures["group_b"])]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]},
    ]):
        require(not any(row["Instances"] for row in page["Reservations"]), "live_orphan_instance_remaining")
    deployment = manager()
    if final:
        require(deployment is None, "live_manager_not_removed")
    else:
        require(deployment and deployment["spec"]["replicas"] == 1 and deployment["status"].get("readyReplicas") == 1
                and deployment["status"].get("observedGeneration", 0) >= deployment["metadata"]["generation"], "live_manager_not_ready")
    live_lifecycle_jobs(fixtures, evidence, aws, gitlab)


def live_clients(args, fixtures):
    import boto3

    session = boto3.Session(profile_name=args.aws_profile, region_name=args.region)
    identity = session.client("sts").get_caller_identity()
    role = re.fullmatch(r"arn:aws:iam::([0-9]{12}):role/([A-Za-z0-9+=,.@_/-]+)", args.expected_role)
    require(role and role[1] == fixtures["account_id"] and identity["Account"] == role[1]
            and re.fullmatch(rf"arn:aws:sts::{role[1]}:assumed-role/{re.escape(role[2].split('/')[-1])}/[^/]+", identity["Arn"]),
            "live_operator_identity_wrong")
    url = urlsplit(args.gitlab_url)
    require(url.scheme == "https" and url.hostname and url.port in (None, 443)
            and not url.username and not url.password and not url.query and not url.fragment
            and url.path in ("", "/gitlab"), "live_gitlab_url_invalid")
    discovered = session.client("ssm").get_parameter(Name="/adp/dev/gitlab/runner-url", WithDecryption=False)["Parameter"]["Value"]
    require(args.gitlab_url == discovered, "live_gitlab_url_not_discovered")
    require(re.fullmatch(rf"arn:aws:secretsmanager:{re.escape(args.region)}:{fixtures['account_id']}:secret:adp/dev/gitlab-admin-token-[A-Za-z0-9]{{6}}",
                         args.admin_secret_arn), "live_admin_secret_scope_wrong")
    ca = ssl.create_default_context(cafile=str(args.ca_file))
    token = session.client("secretsmanager").get_secret_value(SecretId=args.admin_secret_arn)["SecretString"]
    require(isinstance(token, str) and token.startswith("glpat-"), "live_admin_credential_invalid")

    def gitlab(path):
        connection = http.client.HTTPSConnection(url.hostname, context=ca, timeout=10)
        try:
            connection.request("GET", f"{url.path}/api/v4/{path}", headers={"PRIVATE-TOKEN": token})
            response = connection.getresponse()
            if response.status == 404 and re.fullmatch(r"runners/[1-9][0-9]*", path):
                return None
            require(response.status == 200, "live_gitlab_read_failed")
            if path.endswith("/trace"):
                trace = response.read(131073)
                require(len(trace) <= 131072, "live_executor_trace_too_large")
                return trace.decode("utf-8", errors="replace")
            if path.endswith("/artifacts/network-result.json"):
                artifact = response.read(32769)
                require(len(artifact) <= 32768, "live_network_artifact_too_large")
                return json.loads(artifact)
            return json.loads(response.read())
        finally:
            connection.close()

    def manager():
        cluster = session.client("eks").describe_cluster(name=args.cluster)["cluster"]
        require(cluster["arn"].split(":")[4] == fixtures["account_id"], "live_cluster_account_wrong")
        require(cluster["resourcesVpcConfig"]["vpcId"] == fixtures["vpc_id"], "live_jobs_outside_eks_vpc")
        command = ["kubectl", "--kubeconfig", str(args.kubeconfig)]
        env = {**os.environ, "AWS_PROFILE": args.aws_profile, "AWS_REGION": args.region}
        config = json.loads(subprocess.run(command + ["config", "view", "--minify", "-o", "json"],
                            check=True, capture_output=True, timeout=20, env=env).stdout)
        require(config["clusters"][0]["cluster"]["server"] == cluster["endpoint"], "live_kubernetes_context_wrong")
        output = subprocess.run(command + ["get", "deployment", args.manager_deployment,
                          "-n", f"gitlab-runner-{fixtures['group_a']}", "--ignore-not-found", "-o", "json"],
                          check=True, capture_output=True, timeout=20, env=env).stdout
        return json.loads(output) if output.strip() else None
    return session, gitlab, manager


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--host-history", type=Path, action="append", required=True)
    parser.add_argument("--aws-profile", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--expected-role", required=True)
    parser.add_argument("--gitlab-url", required=True)
    parser.add_argument("--admin-secret-arn", required=True)
    parser.add_argument("--ca-file", type=Path, required=True)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--manager-deployment", required=True)
    parser.add_argument("--stage", choices=("pre-teardown", "final"), required=True)
    args = parser.parse_args()
    try:
        fixtures, evidence = private_json(args.fixtures), private_json(args.evidence)
        import host_journal
        histories = [private_json(path) for path in args.host_history]
        require(all(history.get("scope", {}).get("observer_sha256") == host_journal.source_hash()
                    for history in histories), "host_observer_source_wrong")
        evidence["host_histories"] = histories
        lock = ROOT.parents[1] / "runners/versions.lock.json"
        require(evidence["release_lock_sha256"] == hashlib.sha256(lock.read_bytes()).hexdigest(), "release_lock_mismatch")
        result = verify(fixtures, evidence, final=args.stage == "final")
        aws, gitlab, manager = live_clients(args, fixtures)
        live_readback(fixtures, evidence, aws=aws, gitlab=gitlab, manager=manager, final=args.stage == "final")
        result["fresh_independent_api_readbacks"] = "passed"
    except IncompleteEvidence as error:
        print(json.dumps({"verdict": "incomplete", "reason": str(error)}))
        return 1
    except Exception:
        # Provider exceptions may include credentials, URLs and raw responses.
        print(json.dumps({"verdict": "incomplete", "reason": "required independent evidence missing or invalid"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
