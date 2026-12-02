#!/usr/bin/env python3
"""Plan/apply only GitLab project-registry environment wiring.

This is scoped GitLab maintenance, not a whole webhook-infrastructure rollout.
Use the existing authorized setup operator after source review/merge and the
producer admission grant. Code, role, networking and other variables stay intact.
The complete webhook Terraform inputs must retain the same registry setting.
"""
import argparse
import hashlib
import json
import subprocess
from pathlib import Path

import boto3


def desired_variables(current, endpoint):
    if current.get("ADP_GITLAB_MODEL_POLICY_ENABLED", "false").lower() != "false":
        raise ValueError("Do not downgrade existing global protected admission")
    if not endpoint.startswith("https://") or not endpoint.endswith("/internal/v1/agent"):
        raise ValueError("Expected protected gateway endpoint")
    return {
        **current,
        "ADP_GITLAB_MODEL_POLICY_ENABLED": "false",
        "ADP_GITLAB_PROJECT_REGISTRY_ENABLED": "true",
        "ADP_AGENT_CONTROL_ENDPOINT": endpoint,
    }


def snapshot(configuration):
    # Revision and asynchronous status are AWS transport/update metadata.
    ignored = {"ResponseMetadata", "RevisionId", "LastModified", "LastUpdateStatus",
               "LastUpdateStatusReason", "LastUpdateStatusReasonCode"}
    return {k: v for k, v in configuration.items() if k not in ignored}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")
    path.chmod(0o600)


def run(config, plan_path, apply=False):
    sdk = boto3.Session(region_name=config["region"])
    identity = sdk.client("sts").get_caller_identity()
    if identity["Account"] != config["account_id"]:
        raise RuntimeError("Target account mismatch")
    client = sdk.client("lambda")
    current = client.get_function_configuration(FunctionName=config["webhook_function"])
    if current["Role"] != config["producer_role"] or current["LastUpdateStatus"] != "Successful":
        raise RuntimeError("GitLab webhook identity or update state changed")
    endpoint = sdk.client("ssm").get_parameter(
        Name=f"/adp/{config['environment']}/gateway/apigw-invoke-url"
    )["Parameter"]["Value"].rstrip("/") + "/internal/v1/agent"
    variables = desired_variables(current.get("Environment", {}).get("Variables", {}), endpoint)
    desired = snapshot(current)
    desired["Environment"] = {"Variables": variables}
    if not apply:
        plan = {"account": identity["Account"], "function": current["FunctionArn"],
                "revision": current["RevisionId"], "before_sha256": digest(snapshot(current)),
                "after_sha256": digest(desired), "variables": variables,
                "config_sha256": digest(config)}
        write(plan_path, plan)
        return {"planned": True, "changes": snapshot(current) != desired}
    plan = json.loads(plan_path.read_text())
    # Use clean merged source. A local edit cannot silently change a reviewed plan.
    root = Path(__file__).resolve().parents[4]
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--", str(Path(__file__).parent)], cwd=root, check=True)
    subprocess.run(["git", "fetch", "--no-tags", "origin", "main"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "merge-base", "--is-ancestor", "HEAD", "origin/main"], cwd=root, check=True)
    if (plan["account"] != identity["Account"] or plan["function"] != current["FunctionArn"]
            or plan["revision"] != current["RevisionId"] or plan["config_sha256"] != digest(config)
            or plan["before_sha256"] != digest(snapshot(current))
            or plan["variables"] != variables or plan["after_sha256"] != digest(desired)):
        raise RuntimeError("Ingress plan is stale or does not match the bound configuration")
    if snapshot(current) != desired:
        client.update_function_configuration(
            FunctionName=current["FunctionArn"], RevisionId=current["RevisionId"],
            Environment={"Variables": variables},
        )
        client.get_waiter("function_updated_v2").wait(FunctionName=current["FunctionArn"])
    actual = client.get_function_configuration(FunctionName=current["FunctionArn"])
    if snapshot(actual) != desired:
        raise RuntimeError("GitLab ingress configuration readback mismatch")
    receipt = {"account": identity["Account"], "principal": identity["Arn"],
               "function": current["FunctionArn"], "verified": True,
               "before_sha256": plan["before_sha256"], "after_sha256": digest(snapshot(actual)),
               "code_sha256": actual["CodeSha256"], "role_unchanged": actual["Role"] == current["Role"]}
    write(plan_path.with_suffix(".applied.json"), receipt)
    return {"configured": True, "verified": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(run(json.loads(args.config.read_text()), args.plan, args.apply)))
    except Exception as error:
        print(f"GitLab ingress configuration failed ({type(error).__name__})")
        raise SystemExit(1) from None
