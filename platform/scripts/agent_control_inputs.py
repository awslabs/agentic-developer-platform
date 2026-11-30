#!/usr/bin/env python3
"""Retain live-control intent before the normal gateway parameter adoption/plan.

Reads only: Terraform owns the parameter and its existing import path owns any
legacy adoption. Missing runtime configuration still renders off until applied.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from internal_tasks import explicit_selection

GATEWAY = "feature_agent_control_enabled"
WORKER = "agent_control_enabled"
ADDRESS = "aws_ssm_parameter.feature_agent_control"


def choose(saved=None, explicit=None, *, maintenance=False):
    if any(value is not None and type(value) is not bool for value in (saved, explicit)):
        raise ValueError("Live control selection must be boolean")
    # Existing opt-outs survive a new release's default-on inputs.
    if saved is False or explicit is False:
        return False
    if saved is not None:
        return saved
    return False if maintenance else (explicit if explicit is not None else True)


def retained_settings(state):
    saved = state.get("outputs", {}).get("release_configuration", {}).get("value", {})
    if not isinstance(saved, dict) or (GATEWAY in saved and type(saved[GATEWAY]) is not bool):
        raise ValueError("Invalid retained live control selection")
    rows = [instance["attributes"] for resource in state.get("resources", [])
            if resource.get("mode") == "managed" and not resource.get("module")
            and resource.get("type") == "aws_ssm_parameter" and resource.get("name") == "feature_agent_control"
            for instance in resource.get("instances", [])]
    if rows:
        if len(rows) != 1 or rows[0].get("value") not in ("true", "false"):
            raise ValueError("Invalid retained live control parameter")
        return {GATEWAY: rows[0]["value"] == "true"}
    return {GATEWAY: saved[GATEWAY]} if GATEWAY in saved else {}


def aws(region, *args):
    result = subprocess.run(["aws", *args, "--region", region, "--output", "json"],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError("Cannot read live control configuration")
    return json.loads(result.stdout)


def live_setting(account, region, environment):
    name = f"/adp/{environment}/gateway/feature-agent-control"
    document = aws(region, "ssm", "get-parameters", "--names", name)
    parameters, missing = document.get("Parameters", []), document.get("InvalidParameters", [])
    if missing == [name] and not parameters:
        return None
    if (missing or len(parameters) != 1 or parameters[0].get("Name") != name
            or parameters[0].get("ARN") != f"arn:aws:ssm:{region}:{account}:parameter{name}"
            or parameters[0].get("Type") != "String" or parameters[0].get("Value") not in ("true", "false")):
        raise ValueError("Live control needs the exact target String true or false parameter")
    tags = aws(region, "ssm", "list-tags-for-resource", "--resource-type", "Parameter", "--resource-id", name)
    owned = {tag["Key"]: tag["Value"] for tag in tags["TagList"]}
    # Untagged historical operator flags are legitimate. Never adopt a parameter
    # explicitly attributed to a different application, module or environment.
    for key, expected in {"Project": "adp", "Module": "gateway", "Environment": environment}.items():
        if key in owned and owned[key] != expected:
            raise ValueError("Live control parameter has conflicting ownership")
    return parameters[0]["Value"] == "true"


def from_show(document, environment):
    if not isinstance(document, dict) or document.get("format_version") != "1.0":
        raise ValueError("Invalid live control owner state")
    if "values" not in document:
        if set(document) != {"format_version"}:
            raise ValueError("Invalid live control owner state")
        return {}
    values = document["values"]
    rows = []

    def visit(module):
        for resource in module.get("resources", []):
            if resource.get("mode") != "managed" or resource.get("type") != "aws_ssm_parameter":
                continue
            if resource.get("values", {}).get("name") == f"/adp/{environment}/gateway/feature-agent-control":
                if resource.get("address") != ADDRESS:
                    raise ValueError("Live control parameter already has a different Terraform owner")
            if resource.get("address") == ADDRESS:
                if resource["values"].get("name") != f"/adp/{environment}/gateway/feature-agent-control":
                    raise ValueError("Live control owner names a different parameter")
                rows.append({"mode": "managed", "type": "aws_ssm_parameter", "name": "feature_agent_control",
                             "instances": [{"attributes": resource["values"]}]})
        for child in module.get("child_modules", []):
            visit(child)

    visit(values.get("root_module", {}))
    return {"outputs": values.get("outputs", {}), "resources": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--var-file", type=Path, required=True)
    parser.add_argument("--worker-installation-directory", type=Path)
    args = parser.parse_args()
    try:
        state = from_show(json.load(sys.stdin), args.environment)
        saved = retained_settings(state).get(GATEWAY)
        live = live_setting(args.account, args.region, args.environment)
        maintenance = False
        if args.worker_installation_directory:
            record = json.loads((args.worker_installation_directory / "worker-installation.json").read_text())
            if any(record.get(key) != value for key, value in (
                    ("account", args.account), ("region", args.region), ("environment", args.environment))):
                raise ValueError("Worker installation belongs to a different target")
            maintenance = record["initial_mode"] == "maintenance"
        selected = choose(live if live is not None else saved, explicit_selection(args.var_file, GATEWAY),
                          maintenance=maintenance)
        print(json.dumps({GATEWAY: selected}))
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(1, "Cannot retain live control configuration; check target ownership, selection and parameter reads.\n")


if __name__ == "__main__":
    main()
