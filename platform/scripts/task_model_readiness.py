#!/usr/bin/env python3
"""Verify/renew supervisor proof through the installed, bounded probe runtime.

No model default, enrollment, IAM, destination or budget is changed here. The
existing Gateway owns every claim/start/complete and its shared daily envelope.
Use --check for a read-only check with no Kubernetes Job creation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from worker_marker import private_write

ROOT = Path(__file__).resolve().parents[2]
PERSONA = "agent-task-flow-supervisor"
CRONJOB = "persona-model-invocability-probe"
MAX_KEYS = 100


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def parsed_time(value):
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(value.tzinfo is not None, "supervisor_model_evidence_time_invalid")
    return value.astimezone(UTC)


def local_contract():
    profiles = json.loads((ROOT / "modules/agent-factory/agent/src/invocability-probe/task-profiles.json").read_text())
    profile = profiles[PERSONA]
    require(hashlib.sha256(profile["body"].encode()).hexdigest() == profile["digest"], "supervisor_model_contract_invalid")
    return {
        "persona": PERSONA,
        "compatibility_class": "anthropic_messages",
        "harness_contract_revision": profile["revision"],
        "request_shape_sha256": profile["digest"],
    }


def evaluate(snapshot, contract, now=None):
    """A process exit or a no-candidates receipt is never invocability proof."""
    now = now or datetime.now(UTC)
    require(snapshot.get("contract") == contract, "supervisor_model_contract_mismatch")
    default = snapshot.get("default_model")
    require(default and default in snapshot.get("selected_models", []), "supervisor_model_default_unavailable")
    require(set(snapshot["selected_models"]).issubset(snapshot.get("registered_models", [])), "supervisor_model_selection_unsupported")
    keys = snapshot.get("required_keys", [])
    require(
        0 < len(keys) <= MAX_KEYS and {"account_id": snapshot["account"], "region": snapshot["region"], "model_id": default} in keys,
        "supervisor_model_inventory_unavailable",
    )
    missing, proofs = [], []
    for key in keys:
        rows = [
            row
            for row in snapshot.get("evidence", [])
            if all(row.get(k) == v for k, v in key.items()) and all(row.get(k) == v for k, v in contract.items() if k != "persona")
        ]
        valid = [
            row
            for row in rows
            if row.get("outcome") == "proven"
            and row.get("provider_request_id_present") is True
            and parsed_time(row["verified_at"]) <= now < parsed_time(row["expires_at"])
        ]
        if len(valid) == 1:
            proofs.append(valid[0])
        else:
            missing.append(key)
    result = {
        "status": "ready" if not missing else "incomplete",
        "reason": None if not missing else "supervisor_model_proof_missing",
        "contract": contract,
        "default_model": default,
        "required_keys": keys,
        "proofs": proofs,
        "missing_keys": missing,
        "observed_at": snapshot["observed_at"],
        "probe_config": snapshot["probe_config"],
        "cycle": snapshot.get("cycle"),
    }
    if not missing:
        return result
    config = snapshot["probe_config"]
    if config.get("reason"):
        result["reason"] = "supervisor_model_probe_" + config["reason"]
        return result
    if (
        config.get("enabled") is not True
        or config.get("max_slots", 0) <= 0
        or Decimal(config["budget_usd"]) <= 0
        or Decimal(config["attempt_budget_usd"]) <= 0
    ):
        result["reason"] = "supervisor_model_probe_disabled_or_zero_budget"
        return result
    if Decimal(config["attempt_budget_usd"]) > Decimal(config["budget_usd"]):
        result["reason"] = "supervisor_model_probe_cycle_budget_exhausted"
        return result
    allowlist = config.get("model_allowlist", [])
    if allowlist and any(key["model_id"] not in allowlist for key in missing):
        result["reason"] = "supervisor_model_probe_allowlist_excludes_selection"
        return result
    destinations = {(d["account_id"], d["region"]) for d in snapshot.get("destinations", [])}
    if any((key["account_id"], key["region"]) not in destinations for key in missing):
        result["reason"] = "supervisor_model_probe_destination_unavailable"
        return result
    cycle = snapshot.get("cycle")
    if cycle:
        used = sum(cycle["slot_status_counts"].get(s, 0) for s in ("reserved", "started", "completed", "indeterminate"))
        slots = max(cycle["max_slots"], config["max_slots"])
        budget = max(Decimal(cycle["budget_usd"]), Decimal(config["budget_usd"]))
        if (
            cycle["status"] != "active"
            or parsed_time(cycle["expires_at"]) <= now
            or used >= slots
            or (Decimal(cycle["reserved_usd"]) + Decimal(config["attempt_budget_usd"]) > budget)
        ):
            result["reason"] = "supervisor_model_probe_cycle_budget_exhausted"
    return result


def command(args, *, data=None, timeout=60, missing=False):
    response = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if missing and response.returncode and "NotFound" in response.stderr:
        return None
    require(response.returncode == 0, "supervisor_model_dependency_failed")
    return response.stdout


def kube(*args, data=None, missing=False):
    output = command(["kubectl", "--request-timeout=30s", *args, "-o", "json"], data=data, missing=missing)
    return json.loads(output) if output is not None else None


def read_snapshot(record):
    source = Path(__file__).with_name("task_model_snapshot.py").read_text()
    response = subprocess.run(
        [
            "kubectl",
            "--request-timeout=30s",
            "exec",
            "-i",
            "deployment/bedrockgateway",
            "-n",
            "adp-gateway",
            "-c",
            "bedrockgateway",
            "--",
            "env",
            "OTEL_SDK_DISABLED=true",
            "python",
            "-",
            record["account"],
            record["region"],
        ],
        input=source,
        text=True,
        capture_output=True,
        timeout=120,
    )
    try:
        result = json.loads(response.stdout)
    except ValueError:
        raise ValueError("supervisor_model_snapshot_unavailable") from None
    require(response.returncode == 0 and not result.get("error"), result.get("error", "supervisor_model_snapshot_unavailable"))
    require(result.get("account") == record["account"] and result.get("region") == record["region"], "supervisor_model_gateway_target_mismatch")
    return result


def verify_target(record):
    require(record.get("phase") in ("ready", "maintenance"), "supervisor_model_worker_runtime_not_ready")
    actual = json.loads(command(["aws", "sts", "get-caller-identity", "--region", record["region"], "--output", "json"]))
    require(actual["Account"] == record["account"], "supervisor_model_account_mismatch")
    require(command(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).strip() == record["source_sha"], "supervisor_model_source_mismatch")
    cluster = json.loads(
        command(
            [
                "aws",
                "eks",
                "describe-cluster",
                "--name",
                "adp-" + record["environment"] + "-eks-cluster",
                "--region",
                record["region"],
                "--output",
                "json",
            ]
        )
    )["cluster"]
    context = kube("config", "view", "--minify")
    require(
        len(context.get("clusters", [])) == 1 and context["clusters"][0]["cluster"]["server"] == cluster["endpoint"],
        "supervisor_model_cluster_mismatch",
    )
    deployment = kube("get", "deployment", "bedrockgateway", "-n", "adp-gateway")
    containers = deployment["spec"]["template"]["spec"]["containers"]
    gateway = next(c for c in containers if c["name"] == "bedrockgateway")
    require(
        gateway["image"] == record["gateway_image"] and re.search(r"@sha256:[0-9a-f]{64}$", gateway["image"]),
        "supervisor_model_gateway_image_mismatch",
    )
    require(
        deployment.get("status", {}).get("observedGeneration", 0) >= deployment["metadata"]["generation"]
        and deployment.get("status", {}).get("replicas", 0) == deployment["spec"].get("replicas", 1)
        and deployment.get("status", {}).get("updatedReplicas", 0) == deployment["spec"].get("replicas", 1)
        and deployment.get("status", {}).get("readyReplicas", 0) == deployment["spec"].get("replicas", 1)
        and deployment.get("status", {}).get("availableReplicas", 0) == deployment["spec"].get("replicas", 1),
        "supervisor_model_gateway_rollout_incomplete",
    )


def job_manifest(cronjob, record, name, operation):
    spec = cronjob["spec"]
    require(spec.get("suspend") is False, "supervisor_model_probe_scheduler_disabled")
    template = deepcopy(spec["jobTemplate"])
    job = template["spec"]
    pod = job["template"]["spec"]
    containers = pod.get("containers", [])
    require(len(containers) == 1 and pod.get("serviceAccountName") == "persona-model-probe-sa", "supervisor_model_probe_identity_mismatch")
    c = containers[0]
    require(c["image"] == record["worker_image"] and re.search(r"@sha256:[0-9a-f]{64}$", c["image"]), "supervisor_model_probe_image_mismatch")
    require(c.get("command") == ["node", "/app/dist/invocability-probe/index.js"] and not c.get("args"), "supervisor_model_probe_command_mismatch")
    require(
        job.get("parallelism", 1) == job.get("completions", 1) == 1
        and job.get("backoffLimit") == 0
        and pod.get("restartPolicy") == "Never"
        and 0 < job.get("activeDeadlineSeconds", 0) <= 3600,
        "supervisor_model_probe_bounds_invalid",
    )
    env = {e["name"]: e.get("value") for e in c.get("env", [])}
    require(env.get("ADP_PERSONA_MODEL_PROBE_ENABLED") == "true", "supervisor_model_probe_locally_disabled")
    require(
        not any(
            env.get(k)
            for k in (
                "ADP_NATIVE_PROBE_PERSONA",
                "ADP_NATIVE_PROBE_MODEL",
                "ADP_CLAUDE_PROBE_MODEL",
                "ADP_TASK_PROBE_PERSONA",
                "ADP_TASK_INPUT_TRANSPORT",
            )
        ),
        "supervisor_model_probe_selector_conflict",
    )
    c["env"].append({"name": "ADP_TASK_PROBE_PERSONA", "value": PERSONA})
    ttl = job.get("ttlSecondsAfterFinished", 86400)
    require(type(ttl) is int and ttl >= 0, "supervisor_model_probe_bounds_invalid")
    job["ttlSecondsAfterFinished"] = min(ttl, 86400)
    labels = dict(template.get("metadata", {}).get("labels", {}), **{"adp.aws-e.io/probe-trigger": "supervisor-installation"})
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "namespace": "adp-agents",
            "labels": labels,
            "annotations": {
                "adp.aws-e.io/source-cronjob-uid": cronjob["metadata"]["uid"],
                "adp.aws-e.io/installation-source": record["source_sha"],
                "adp.aws-e.io/probe-operation": operation,
            },
        },
        "spec": job,
    }


def save(directory, value):
    path = Path(directory) / "worker-installation.json"
    record = json.loads(path.read_text())
    record["human_tasks"]["model_proof"] = value
    private_write(path, json.dumps(record, indent=2))


def parse_result(log):
    for line in reversed(log.splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and type(value.get("claimed")) is bool:
            return {k: value[k] for k in ("claimed", "reason", "model_id", "status", "outcome", "evidence_recorded") if k in value}
    return {"reason": "probe_receipt_unavailable"}


def recover_created_job(job, attempt, record):
    """Adopt only our exact operation after an uncertain create acknowledgment."""
    require(isinstance(job, dict), "supervisor_model_probe_creation_unconfirmed")
    metadata, spec = job.get("metadata", {}), job.get("spec", {})
    annotations = metadata.get("annotations", {})
    pod = spec.get("template", {}).get("spec", {})
    containers = pod.get("containers", [])
    require(
        metadata.get("name") == attempt["name"]
        and metadata.get("namespace") == "adp-agents"
        and bool(metadata.get("uid"))
        and annotations.get("adp.aws-e.io/probe-operation") == attempt["operation"]
        and annotations.get("adp.aws-e.io/installation-source") == record["source_sha"]
        and annotations.get("adp.aws-e.io/source-cronjob-uid") == attempt["cronjob_uid"]
        and pod.get("serviceAccountName") == "persona-model-probe-sa"
        and len(containers) == 1,
        "supervisor_model_probe_creation_binding_mismatch",
    )
    container = containers[0]
    env = {e["name"]: e.get("value") for e in container.get("env", [])}
    require(
        container.get("image") == record["worker_image"]
        and container.get("name") == "persona-model-probe"
        and container.get("command") == ["node", "/app/dist/invocability-probe/index.js"]
        and not container.get("args")
        and env.get("ADP_TASK_PROBE_PERSONA") == PERSONA
        and env.get("ADP_PERSONA_MODEL_PROBE_ENABLED") == "true"
        and spec.get("parallelism", 1) == spec.get("completions", 1) == 1
        and spec.get("backoffLimit") == 0
        and spec.get("activeDeadlineSeconds") == attempt["deadline_seconds"]
        and pod.get("restartPolicy") == "Never",
        "supervisor_model_probe_creation_runtime_mismatch",
    )
    return metadata["uid"]


def wait_job(attempt):
    deadline = time.monotonic() + attempt["deadline_seconds"] + 60
    while time.monotonic() < deadline:
        job = kube("get", "job", attempt["name"], "-n", "adp-agents")
        require(job["metadata"]["uid"] == attempt["uid"], "supervisor_model_probe_job_replaced")
        terminal = [
            c["type"]
            for c in job.get("status", {}).get("conditions", [])
            if c.get("status") == "True" and c.get("type") in ("Complete", "Failed", "FailureTarget")
        ]
        if terminal:
            log = command(
                [
                    "kubectl",
                    "--request-timeout=30s",
                    "logs",
                    "job/" + attempt["name"],
                    "-n",
                    "adp-agents",
                    "-c",
                    "persona-model-probe",
                    "--tail=50",
                    "--limit-bytes=16384",
                ]
            )
            return {"terminal": terminal, "result": parse_result(log)}
        time.sleep(5)
    raise ValueError("supervisor_model_probe_job_timeout")


def run(directory, check=False):
    record = json.loads((Path(directory) / "worker-installation.json").read_text())
    if record.get("human_tasks", {}).get("selected") is False:
        return {"status": "skipped", "reason": "human_tasks_not_selected"}
    require(record.get("human_tasks", {}).get("selected") is True, "supervisor_model_task_selection_unavailable")
    verify_target(record)
    contract = local_contract()
    installation = {key: record[key] for key in ("account", "region", "environment", "source_sha", "worker_image", "gateway_image")}
    attempts = record["human_tasks"].get("model_proof", {}).get("attempts", [])
    for _ in range(MAX_KEYS + 1):
        snapshot = read_snapshot(record)
        result = dict(evaluate(snapshot, contract), attempts=attempts, installation=installation)
        save(directory, result)
        if result["status"] == "ready" or check:
            return result
        pending = next((a for a in attempts if "terminal" not in a), None)
        if not pending and result["reason"] != "supervisor_model_proof_missing":
            return result
        if pending is None:
            require(len(attempts) < MAX_KEYS, "supervisor_model_probe_attempt_limit")
            cronjob = kube("get", "cronjob", CRONJOB, "-n", "adp-agents")
            operation = str(uuid4())
            name = "supervisor-probe-" + operation
            manifest = job_manifest(cronjob, record, name, operation)
            pending = {
                "name": name,
                "operation": operation,
                "deadline_seconds": manifest["spec"]["activeDeadlineSeconds"],
                "cronjob_uid": cronjob["metadata"]["uid"],
                "created_at": datetime.now(UTC).isoformat(),
            }
            attempts.append(pending)
            save(directory, dict(result, attempts=attempts))
            job = kube("create", "-f", "-", data=json.dumps(manifest))
            pending["uid"] = job["metadata"]["uid"]
            save(directory, dict(result, attempts=attempts))
        elif not pending.get("uid"):
            job = kube("get", "job", pending["name"], "-n", "adp-agents", missing=True)
            pending["uid"] = recover_created_job(job, pending, record)
            save(directory, dict(result, attempts=attempts))
        pending.update(wait_job(pending))
        after = dict(evaluate(read_snapshot(record), contract), attempts=attempts, installation=installation)
        if after["status"] == "ready":
            verify_target(record)
        if after["status"] != "ready" and ("Complete" not in pending["terminal"] or pending["result"].get("outcome") != "proven"):
            after["reason"] = "supervisor_model_probe_" + pending["result"].get("reason", "not_proven")
            save(directory, after)
            return after
        save(directory, after)
        if after["status"] == "ready":
            return after
    raise ValueError("supervisor_model_probe_attempt_limit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args.directory, args.check)
    except (ValueError, KeyError, TypeError, StopIteration, OSError, subprocess.SubprocessError) as exc:
        reason = str(exc) if type(exc) is ValueError and str(exc).startswith("supervisor_model_") else "supervisor_model_dependency_failed"
        result = {"status": "incomplete", "reason": reason}
        path = args.directory / "worker-installation.json"
        if path.exists():
            old = json.loads(path.read_text()).get("human_tasks", {}).get("model_proof", {})
            save(args.directory, dict(old, **result))
    print(json.dumps(result))
    return 0 if result["status"] in ("ready", "skipped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
