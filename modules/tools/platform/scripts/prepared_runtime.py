"""Private first-install bindings. These are never qualified release metadata."""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess

from release_plan import Refused, require, unique_object

OWNER = "adp.io/tools-install-owner"
OBJECTS = {
    ("Deployment", "tools-facade"), ("Service", "tools-facade"),
    ("ServiceAccount", "tools-facade"), ("ServiceAccount", "tools-facade-reconciler"),
    ("CronJob", "tools-facade-reconciler"),
}
FIELDS = {
    "version", "status", "qualification_status", "account", "region", "environment",
    "source_revision", "cluster", "owner", "gateway_id", "gateway_arn", "gateway_url",
    "gateway_role_arn", "gateway_kms_key_arn", "interceptor_lambda_arn", "assertion_key_arn",
    "reconciler_key_arn", "facade_role_arn", "execution_table", "auth_base", "facade_image",
}


def validate(value):
    require(isinstance(value, dict) and set(value) == FIELDS, "unexpected prepared binding fields")
    require(value["version"] == 1 and value["status"] == "prepared"
            and value["qualification_status"] == "not_run", "prepared bindings cannot claim qualification")
    account, region, env = (value[key] for key in ("account", "region", "environment"))
    require(isinstance(account, str) and re.fullmatch(r"[0-9]{12}", account)
            and isinstance(region, str) and re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region)
            and env in {"dev", "prod"}, "invalid prepared target")
    patterns = {
        "source_revision": r"[a-f0-9]{40}", "owner": r"[a-f0-9]{64}",
        "cluster": r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", "gateway_id": r"[A-Za-z0-9_-]+",
        "assertion_key_arn": rf"arn:aws:kms:{region}:{account}:key/[a-f0-9-]+",
        "reconciler_key_arn": rf"arn:aws:kms:{region}:{account}:key/[a-f0-9-]+",
        "gateway_kms_key_arn": rf"arn:aws:kms:{region}:{account}:key/[a-f0-9-]+",
        "auth_base": rf"https://[a-z0-9]+\.execute-api\.{region}\.amazonaws\.com/[A-Za-z0-9_-]{{1,128}}",
        "facade_image": rf"{account}\.dkr\.ecr\.{region}\.amazonaws\.com/adp-tools-facade@sha256:[a-f0-9]{{64}}",
    }
    require(all(isinstance(value[key], str) and re.fullmatch(pattern, value[key]) for key, pattern in patterns.items()),
            "invalid prepared runtime reference")
    expected = {
        "gateway_arn": f"arn:aws:bedrock-agentcore:{region}:{account}:gateway/{value['gateway_id']}",
        "gateway_url": f"https://{value['gateway_id']}.gateway.bedrock-agentcore.{region}.amazonaws.com/mcp",
        "gateway_role_arn": f"arn:aws:iam::{account}:role/adp-tools-{env}-gateway",
        "interceptor_lambda_arn": f"arn:aws:lambda:{region}:{account}:function:adp-tools-{env}-interceptor:live",
        "facade_role_arn": f"arn:aws:iam::{account}:role/adp-{env}-role-tools-facade",
        "execution_table": f"adp-tools-{env}-executions",
    }
    require(all(value[key] == expected_value for key, expected_value in expected.items()),
            "prepared runtime identity mismatch")
    require(len({value[key] for key in ("assertion_key_arn", "reconciler_key_arn", "gateway_kms_key_arn")}) == 3,
            "separate gateway, execution and cleanup keys required")
    return value


def gateway_readback(binding, actual):
    require(actual.get("status") == "READY", "prepared gateway is not READY")
    for field, api in {"gateway_id": "gatewayId", "gateway_arn": "gatewayArn", "gateway_url": "gatewayUrl",
                       "gateway_role_arn": "roleArn", "gateway_kms_key_arn": "kmsKeyArn"}.items():
        require(actual.get(api) == binding[field], "prepared gateway differs from live readback")
    require(actual.get("authorizerType") == "AWS_IAM" and actual.get("protocolType") == "MCP"
            and actual.get("name") == "adp-tools", "prepared gateway authority mismatch")
    require(actual.get("interceptorConfigurations") == [{
        "interceptionPoints": ["REQUEST", "RESPONSE"],
        "interceptor": {"lambda": {"arn": binding["interceptor_lambda_arn"]}},
        "inputConfiguration": {"passRequestHeaders": True},
    }], "prepared gateway interceptor differs from live readback")


def merge(current, desired):
    result = deepcopy(current)
    for key, value in desired.items():
        result[key] = merge(result.get(key, {}), value) if isinstance(value, dict) else deepcopy(value)
    return result


def mutation(current, desired, owner):
    """Create only absent named objects; updates require owner + UID + version CAS."""
    metadata = desired.get("metadata", {})
    require((desired.get("kind"), metadata.get("name")) in OBJECTS
            and metadata.get("namespace") == "adp-gateway", "unrelated facade object")
    desired = deepcopy(desired)
    desired["metadata"].setdefault("annotations", {})[OWNER] = owner
    if current is None:
        return "create", desired
    prior = current.get("metadata", {})
    require(prior.get("annotations", {}).get(OWNER) == owner and prior.get("uid")
            and prior.get("resourceVersion") and not prior.get("deletionTimestamp"),
            "existing facade object requires original installer ownership")
    require(current.get("kind") == desired["kind"] and prior.get("name") == metadata["name"]
            and prior.get("namespace") == metadata["namespace"], "facade object identity mismatch")
    patch = [{"op": "test", "path": "/metadata/uid", "value": prior["uid"]},
             {"op": "test", "path": "/metadata/resourceVersion", "value": prior["resourceVersion"]}]
    for field in ("labels", "annotations"):
        if field in desired["metadata"]:
            patch.append({"op": "add", "path": f"/metadata/{field}",
                          "value": merge(prior.get(field, {}), desired["metadata"][field])})
    for field in ("spec", "automountServiceAccountToken"):
        if field in desired:
            patch.append({"op": "add", "path": f"/{field}", "value": (
                merge(current.get(field, {}), desired[field]) if isinstance(desired[field], dict) else desired[field])})
    return "patch", patch


def command(*args):
    # Never print runtime contents or provider errors to a public deployment log.
    result = subprocess.run(args, capture_output=True, check=False)
    require(result.returncode == 0, "prepared runtime command failed; preserve original state")
    return result.stdout


def kubectl_get(kind, name):
    raw = command("kubectl", "get", kind, name, "-n", "adp-gateway", "--ignore-not-found", "-o", "json")
    return json.loads(raw) if raw.strip() else None


def apply_objects(binding, directory):
    desired = []
    for path in sorted(Path(directory).glob("*.yaml")):
        desired.append(json.loads(command("kubectl", "create", "--dry-run=client", "-f", str(path), "-o", "json")))
    require({(obj.get("kind"), obj.get("metadata", {}).get("name")) for obj in desired} == OBJECTS
            and len(desired) == len(OBJECTS), "complete named facade manifests required")
    desired.sort(key=lambda obj: {"ServiceAccount": 0, "Service": 1, "Deployment": 2, "CronJob": 3}[obj["kind"]])
    # Review every object's current ownership before the first mutation.
    for obj in desired:
        mutation(kubectl_get(obj["kind"], obj["metadata"]["name"]), obj, binding["owner"])
    for obj in desired:
        action, value = mutation(kubectl_get(obj["kind"], obj["metadata"]["name"]), obj, binding["owner"])
        path = Path(directory) / f"{obj['kind']}-{obj['metadata']['name']}.json"
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        if action == "create":
            command("kubectl", "create", "-f", str(path))
        else:
            command("kubectl", "patch", obj["kind"], obj["metadata"]["name"], "-n", "adp-gateway",
                    "--type=json", "--patch-file", str(path))


def gateway_patch(current, binding):
    metadata, data = current.get("metadata", {}), current.get("data", {})
    require(current.get("kind") == "ConfigMap" and metadata.get("name") == "bedrockgateway-config"
            and metadata.get("namespace") == "adp-gateway" and metadata.get("uid")
            and metadata.get("resourceVersion"), "existing gateway ConfigMap required")
    updates = {"ADP_TOOLS_GATEWAY_ROLE_ARN": binding["gateway_role_arn"],
               "ADP_TOOLS_FACADE_ROLE_ARN": binding["facade_role_arn"],
               "ADP_TOOLS_ASSERTION_KEY_ARN": binding["assertion_key_arn"]}
    require(all(key in data for key in updates), "existing gateway tools configuration slots required")
    # The core owns this exact role; Installer.target already reads it back.
    # Keep the private v1 binding schema while filling the previously omitted
    # runtime slot on existing three-slot gateway installations.
    updates["ADP_TOOLS_RECONCILER_ROLE_ARN"] = f"arn:aws:iam::{binding['account']}:role/adp-{binding['environment']}-role-tools-reconciler"
    require(all(data.get(key, "") in ("", value) for key, value in updates.items()),
            "gateway is bound to another tools installation")
    patch = [{"op": "test", "path": "/metadata/uid", "value": metadata["uid"]},
             {"op": "test", "path": "/metadata/resourceVersion", "value": metadata["resourceVersion"]}]
    patch.extend({"op": "replace" if key in data else "add", "path": f"/data/{key}", "value": value}
                 for key, value in updates.items() if data.get(key) != value)
    return patch, {**data, **updates}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "objects"))
    parser.add_argument("--bindings", required=True, type=Path)
    parser.add_argument("--directory", type=Path)
    args = parser.parse_args()
    try:
        binding = validate(json.loads(args.bindings.read_text(), object_pairs_hook=unique_object))
        actual = json.loads(command("aws", "sts", "get-caller-identity", "--output", "json"))
        require(actual["Account"] == binding["account"], "prepared runtime account mismatch")
        gateway_readback(binding, json.loads(command("aws", "bedrock-agentcore-control", "get-gateway",
                         "--gateway-identifier", binding["gateway_id"], "--region", binding["region"], "--output", "json")))
        if args.action == "objects":
            require(args.directory is not None, "rendered facade directory required")
            apply_objects(binding, args.directory)
        return 0
    except (Refused, OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Prepared runtime refused: {error if isinstance(error, Refused) else type(error).__name__}\n")


if __name__ == "__main__":
    raise SystemExit(main())
