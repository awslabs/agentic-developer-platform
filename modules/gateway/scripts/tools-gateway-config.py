#!/usr/bin/env python3
"""Resolve published or already prepared Tools bindings without publishing a release."""

import argparse
import hashlib
import json
import re
import subprocess

PARAMETERS = {
    "ADP_TOOLS_GATEWAY_ROLE_ARN": "target-role-arn",
    "ADP_TOOLS_FACADE_ROLE_ARN": "caller-role-arn",
    "ADP_TOOLS_ASSERTION_KEY_ARN": "assertion-signing-key-arn",
}
RECONCILER = "ADP_TOOLS_RECONCILER_ROLE_ARN"
VARIABLES = (*PARAMETERS, RECONCILER)
PREPARED = "adp.io/tools-prepared"


def reconciler_role(account, environment):
    # platform/infra.tools_reconciler_irsa_role_arn owns this canonical role.
    # No new role, IAM grant or fourth published SSM parameter is introduced.
    return f"arn:aws:iam::{account}:role/adp-{environment}-role-tools-reconciler"


def validate(values, account, region, environment, *, prepared=False):
    role = rf"arn:aws:iam::{account}:role/[A-Za-z0-9_+=,.@/-]+"
    key_id = r"(?:[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}|mrk-[a-f0-9]{32})"
    patterns = (role, role, rf"arn:aws:kms:{re.escape(region)}:{account}:key/{key_id}")
    if any(not isinstance(values.get(name), str) or not re.fullmatch(pattern, values[name])
           for name, pattern in zip(PARAMETERS, patterns)):
        raise ValueError("Tools bindings must name roles and an immutable key in the selected target")
    if prepared and (values["ADP_TOOLS_GATEWAY_ROLE_ARN"] != f"arn:aws:iam::{account}:role/adp-tools-{environment}-gateway"
                     or values["ADP_TOOLS_FACADE_ROLE_ARN"] != f"arn:aws:iam::{account}:role/adp-{environment}-role-tools-facade"):
        raise ValueError("Prepared Tools roles belong to another installation")
    if RECONCILER in values and values[RECONCILER] != reconciler_role(account, environment):
        raise ValueError("Tools cleanup role differs from the installed core identity")
    return values


def published(response, account, region, environment):
    names = {f"/adp/{environment}/tools/{suffix}": key for key, suffix in PARAMETERS.items()}
    entries, missing = response.get("Parameters"), response.get("InvalidParameters")
    if not isinstance(entries, list) or not isinstance(missing, list):
        raise ValueError("Incomplete Tools parameter response")
    found = [entry.get("Name") for entry in entries if isinstance(entry, dict)]
    if (len(found) != len(entries) or len(set(found + missing)) != len(names)
            or set(found + missing) != set(names) or len(found + missing) != len(names)):
        raise ValueError("Unexpected Tools parameter inventory")
    if not entries:
        return None
    if missing or any(entry.get("Type") != "String" for entry in entries):
        raise ValueError("Tools release bindings are incomplete")
    return validate({names[entry["Name"]]: entry.get("Value") for entry in entries}, account, region, environment)


def identity(value, kind, name):
    metadata = value.get("metadata", {})
    if (value.get("kind") != kind or metadata.get("name") != name or metadata.get("namespace") != "adp-gateway"
            or not metadata.get("uid") or not metadata.get("resourceVersion") or metadata.get("deletionTimestamp")):
        raise ValueError("Tools gateway object identity is unavailable")


def configured(current):
    if current is None:
        return dict.fromkeys(VARIABLES, "")
    identity(current, "ConfigMap", "bedrockgateway-config")
    data = current.get("data", {})
    values = {key: data.get(key, "") for key in PARAMETERS}
    # Preserve absence separately from an explicitly cleared cleanup binding.
    if RECONCILER in data:
        values[RECONCILER] = data[RECONCILER]
    if any(not isinstance(value, str) for value in values.values()):
        raise ValueError("Tools gateway configuration is malformed")
    return values


def prepared(values, deployment, account, region, environment):
    validate(values, account, region, environment, prepared=True)
    if deployment is None:
        raise ValueError("Prepared Tools gateway deployment is unavailable")
    identity(deployment, "Deployment", "bedrockgateway")
    # This is the existing installer.runtime() restart marker, including its final
    # newline. It preserves that installation; it is not qualified release metadata.
    legacy = {key: values[key] for key in PARAMETERS}
    complete = {**legacy, RECONCILER: reconciler_role(account, environment)}
    candidates = [legacy, complete] if RECONCILER in values else [legacy]
    hashes = {hashlib.sha256((json.dumps(candidate, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()
              for candidate in candidates}
    marker = deployment.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {}).get(PREPARED)
    if marker not in hashes:
        raise ValueError("Tools bindings do not match the prepared installation")
    return complete


def read_command(*args, absent=False, missing_parameter=False):
    result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    if result.returncode:
        if missing_parameter and "(ParameterNotFound)" in result.stderr:
            return None
        raise ValueError("Cannot read Tools configuration; deployment refused")
    if absent and not result.stdout.strip():
        return None
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError("Tools configuration response is malformed")
    return value


def read_parameters(region, environment):
    # The maintained deployment role grants GetParameter for these three names.
    response = {"Parameters": [], "InvalidParameters": []}
    for suffix in PARAMETERS.values():
        name = f"/adp/{environment}/tools/{suffix}"
        item = read_command("aws", "ssm", "get-parameter", "--name", name,
                            "--region", region, "--output", "json", missing_parameter=True)
        if item is None:
            response["InvalidParameters"].append(name)
        else:
            parameter = item.get("Parameter")
            if not isinstance(parameter, dict) or parameter.get("Name") != name:
                raise ValueError("Unexpected Tools parameter response")
            response["Parameters"].append(parameter)
    return response


def resolve(account, region, environment):
    response = read_parameters(region, environment)
    values = published(response, account, region, environment)
    if values is not None:
        return {**values, RECONCILER: reconciler_role(account, environment)}
    current = read_command("kubectl", "get", "configmap", "bedrockgateway-config", "-n", "adp-gateway",
                           "--ignore-not-found", "-o", "json", absent=True)
    values = configured(current)
    if not any(values.values()):
        # Missing or explicitly cleared configuration stays off, including after cleanup.
        return dict.fromkeys(VARIABLES, "")
    deployment = read_command("kubectl", "get", "deployment", "bedrockgateway", "-n", "adp-gateway",
                              "--ignore-not-found", "-o", "json", absent=True)
    return prepared(values, deployment, account, region, environment)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment")
    parser.add_argument("region")
    parser.add_argument("account")
    args = parser.parse_args()
    if not (re.fullmatch(r"[a-z][a-z0-9-]{0,31}", args.environment)
            and re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]+", args.region) and re.fullmatch(r"[0-9]{12}", args.account)):
        raise SystemExit("Invalid Tools deployment target")
    try:
        values = resolve(args.account, args.region, args.environment)
        print(" ".join(values[key] for key in VARIABLES))
    except (ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.TimeoutExpired):
        raise SystemExit("Cannot resolve complete published or prepared Tools bindings; deployment refused") from None


if __name__ == "__main__":
    main()
