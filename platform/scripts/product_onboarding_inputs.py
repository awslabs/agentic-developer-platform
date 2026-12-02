#!/usr/bin/env python3
"""Retain the optional guided Product onboarding setting before canonical Terraform adoption."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

INPUT = "product_onboarding_enabled"


def retained_settings(state):
    saved = state.get("outputs", {}).get("release_configuration", {}).get("value", {})
    if not isinstance(saved, dict) or (INPUT in saved and type(saved[INPUT]) is not bool):
        raise ValueError("Invalid retained Product onboarding configuration")
    matches = [instance["attributes"] for resource in state.get("resources", [])
               if resource.get("mode") == "managed" and not resource.get("module")
               and resource.get("type") == "aws_ssm_parameter" and resource.get("name") == INPUT
               for instance in resource.get("instances", [])]
    if matches:
        if len(matches) != 1 or matches[0].get("value") not in ("true", "false"):
            raise ValueError("Invalid retained Product onboarding parameter")
        return {INPUT: matches[0]["value"] == "true"}
    return {INPUT: saved[INPUT]} if INPUT in saved else {}


def live_setting(document, name):
    parameters = document.get("Parameters", [])
    missing = document.get("InvalidParameters", [])
    if missing == [name] and not parameters:
        return None
    if (missing or len(parameters) != 1 or parameters[0].get("Name") != name
            or parameters[0].get("Type") != "String" or parameters[0].get("Value") not in ("true", "false")):
        raise ValueError("Product onboarding parameter must be an exact String true or false")
    return parameters[0]["Value"] == "true"


def read_live(region, environment):
    name = f"/adp/{environment}/gateway/product-onboarding-enabled"
    result = subprocess.run(["aws", "ssm", "get-parameters", "--region", region,
                             "--names", name, "--output", "json"],
                            text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError("Cannot read Product onboarding setting before adoption")
    return json.loads(result.stdout)


def from_show(document):
    """Only the exact root owner and retained output may supply a workflow input."""
    if not isinstance(document, dict) or document.get("format_version") != "1.0":
        raise ValueError("Invalid Product onboarding owner state")
    if "values" not in document:
        if set(document) != {"format_version"}:
            raise ValueError("Invalid Product onboarding owner state")
        return {}
    values = document["values"]
    resources = [{"mode": "managed", "type": "aws_ssm_parameter", "name": INPUT,
                  "instances": [{"attributes": resource["values"]}]}
                 for resource in values.get("root_module", {}).get("resources", [])
                 if resource.get("address") == "aws_ssm_parameter." + INPUT
                 and resource.get("mode") == "managed"]
    return {"outputs": values.get("outputs", {}), "resources": resources}


def choose(mode, live, saved, *, update=False):
    if mode not in ("", "on", "off") or (live is not None and type(live) is not bool):
        raise ValueError("Invalid Product onboarding selection")
    if not isinstance(saved, dict) or (INPUT in saved and type(saved[INPUT]) is not bool):
        raise ValueError("Invalid retained Product onboarding selection")
    if mode:
        return mode == "on"
    if live is not None:
        return live
    return saved.get(INPUT, False)


def configuration(path):
    if path.suffix == ".json":
        values = json.loads(path.read_text())
        if not isinstance(values, dict):
            raise ValueError("Invalid Product onboarding input file")
        return values
    assignments = re.findall(r"^\s*product_onboarding_enabled\s*=\s*(.*)$", path.read_text(), re.M)
    if not assignments:
        return {}
    match = re.fullmatch(r"(true|false)\s*(?:#.*|//.*)?", assignments[0])
    if len(assignments) != 1 or not match:
        raise ValueError("Product onboarding input must be a literal boolean")
    return {INPUT: match[1] == "true"}


def prepare(args, *, read=None):
    name = f"/adp/{args.environment}/gateway/product-onboarding-enabled"
    if read is None:
        read = lambda: read_live(args.region, args.environment)
    live = live_setting(read(), name)
    saved = json.loads(args.preserved.read_text()) if args.preserved else configuration(args.var_file)
    binding = {"account": args.account, "region": args.region, "environment": args.environment,
               "mode": args.mode, "update": args.preserved is not None,
               "product_profile_selected": args.product_profile_selected}
    if args.product_profile_selected not in ("true", "false"):
        raise ValueError("The selected Product profile setting is required")
    if args.resume:
        original = json.loads(args.receipt.read_text())
        if (original.get("binding") != binding or type(original.get("selected")) is not bool
                or "before" not in original or (original["before"] is not None and type(original["before"]) is not bool)):
            raise ValueError("Product onboarding selection differs from the original invocation")
        selected = original["selected"]
        # A completed own apply can have materialized the selected SSM value.
        # Any other live change must be reconciled before continuing this run.
        if live not in (original["before"], selected):
            raise ValueError("Product onboarding setting changed during deployment")
    else:
        selected = choose(args.mode, live, saved, update=args.preserved is not None)
        if selected and args.product_profile_selected != "true":
            raise ValueError("Product onboarding requires Product profiles; select --product-profile on")
        args.receipt.write_text(json.dumps({"binding": binding, "before": live, "selected": selected}, indent=2) + "\n")
        args.receipt.chmod(0o600)
    if selected and args.product_profile_selected != "true":
        raise ValueError("Product onboarding requires Product profiles; select --product-profile on")
    if args.preserved:
        saved[INPUT] = selected
        args.preserved.write_text(json.dumps(saved, indent=2) + "\n")
        args.preserved.chmod(0o600)
    return str(selected).lower()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--mode", choices=("", "on", "off"), default="")
    parser.add_argument("--product-profile-selected", choices=("true", "false"))
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--preserved", type=Path)
    parser.add_argument("--var-file", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--retain-from-stdin", action="store_true", help="Retain workflow inputs from terraform show -json and live SSM")
    arguments = parser.parse_args()
    try:
        if arguments.retain_from_stdin:
            saved = retained_settings(from_show(json.load(sys.stdin)))
            name = f"/adp/{arguments.environment}/gateway/product-onboarding-enabled"
            live = live_setting(read_live(arguments.region, arguments.environment), name)
            print(json.dumps({INPUT: choose("", live, saved)}))
        else:
            if arguments.receipt is None or arguments.var_file is None:
                raise ValueError("Installation requires its receipt and source inputs")
            print(prepare(arguments))
    except (ValueError, OSError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
        parser.exit(1, "Cannot preserve Product onboarding selection; enable Product profiles first and review the target setting and retained receipt.\n")
