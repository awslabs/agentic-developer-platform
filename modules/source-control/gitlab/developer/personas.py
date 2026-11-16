#!/usr/bin/env python3
"""Update only personas on an existing Product GitLab registration.

Run after the selected personas' gateway and worker source is deployed. Retains
all credentials, webhook configuration, Product bindings and unrelated roots.
"""
import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import boto3

SUPPORTED = frozenset({"agent-codex-developer", "agent-codex-architect", "agent-codex-product",
                       "agent-codex-intent-refinement", "agent-codex-reviewer", "agent-codex-pm", "agent-codex-operations"})


def desired_bindings(current, config, personas):
    if not isinstance(personas, list) or not personas or len(personas) != len(set(personas)) or not set(personas) <= SUPPORTED:
        raise ValueError("Unsupported GitLab persona selection")
    rows = [row for row in current if row.get("source") == "gitlab" and row.get("instance") == config["instance"]
            and row.get("project_id") == config["gitlab_project_id"]]
    if len(rows) != 1:
        raise ValueError("Exactly one existing Product registration required")
    selected = rows[0]
    expected = {"tenant_id": config["tenant_id"], "product_id": config["product_id"], "adp_project_id": config["adp_project_id"],
                "repo": config["repository"], "producer_role": config["producer_role"]}
    if any(selected.get(key) != value for key, value in expected.items()):
        raise ValueError("Existing Product registration identity mismatch")
    updated = {**selected, "personas": sorted(personas)}
    if "operations" in config or "agent-codex-operations" in personas:
        import sys
        from datetime import timedelta
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "gateway"))
        from src.agentauth.gitlab_operations_scope import GitlabOperationsScope

        raw = config.get("operations", selected.get("operations"))
        scope = GitlabOperationsScope.model_validate(raw)
        if not datetime.now(UTC) < scope.expires_at <= datetime.now(UTC) + timedelta(hours=24):
            raise ValueError("GitLab CI recovery registration must expire within 24 hours")
        updated["operations"] = scope.model_dump(mode="json")
    return [updated if row is selected else row for row in current]


def update(config, personas, expected_version, output):
    sdk = boto3.Session(region_name=config["region"])
    identity = sdk.client("sts").get_caller_identity()
    if identity["Account"] != config["account_id"]:
        raise RuntimeError("Target account mismatch")
    ssm = sdk.client("ssm")
    name = f"/adp/{config['environment']}/gateway/model-root-bindings"
    current = ssm.get_parameter(Name=name)["Parameter"]
    if current["Version"] != expected_version:
        raise RuntimeError("Registration version changed; reconcile current inputs")
    before = json.loads(current["Value"])
    desired = desired_bindings(before, config, personas)
    output.mkdir(parents=True, exist_ok=True)
    backup = output / f"bindings-before-v{expected_version}.json"
    if not backup.exists():
        backup.write_text(json.dumps(current, default=str, indent=2) + "\n")
        backup.chmod(0o600)
    if before != desired:
        if ssm.get_parameter(Name=name)["Parameter"]["Version"] != expected_version:
            raise RuntimeError("Concurrent registration update; no write performed")
        ssm.put_parameter(Name=name, Type="String", Value=json.dumps(desired, sort_keys=True), Overwrite=True)
    actual = ssm.get_parameter(Name=name)["Parameter"]
    if json.loads(actual["Value"]) != desired:
        raise RuntimeError("Registration readback changed; reconcile before runtime reload")
    (output / "gateway-model-root-bindings.json").write_text(json.dumps({"model_root_bindings": desired}, indent=2) + "\n")
    receipt = {"at": datetime.now(UTC).isoformat(), "account": identity["Account"], "principal": identity["Arn"],
               "parameter": name, "version": actual["Version"], "personas": sorted(personas),
               "bindings_sha256": hashlib.sha256(json.dumps(desired, sort_keys=True).encode()).hexdigest(),
               "runtime_reload_verified": False}
    (output / "personas-registration.json").write_text(json.dumps(receipt, indent=2) + "\n")
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--personas", nargs="+", required=True)
    parser.add_argument("--expected-version", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(update(json.loads(args.config.read_text()), args.personas, args.expected_version, args.output)))
