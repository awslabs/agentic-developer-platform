#!/usr/bin/env python3
"""Retain the installed personal GitHub access choice without exposing state."""

import json
import re
import sys

INPUT = "github_user_access_enabled"
ADDRESS = "aws_ssm_parameter." + INPUT


def retained_settings(state):
    saved = state.get("outputs", {}).get("release_configuration", {}).get("value", {})
    if not isinstance(saved, dict) or (INPUT in saved and type(saved[INPUT]) is not bool):
        raise ValueError("Invalid retained personal GitHub access selection")
    owners = [resource for resource in state.get("resources", [])
              if resource.get("mode") == "managed" and not resource.get("module")
              and resource.get("type") == "aws_ssm_parameter" and resource.get("name") == INPUT]
    if owners:
        if len(owners) != 1 or len(owners[0].get("instances", [])) != 1:
            raise ValueError("Invalid retained personal GitHub access owner")
        instance = owners[0]["instances"][0]
        row = instance["attributes"]
        if ("index_key" in instance or "deposed" in instance or row.get("type") != "String"
                or row.get("value") not in ("true", "false")
                or not isinstance(row.get("name"), str)
                or not re.fullmatch(r"/adp/[a-z][a-z0-9-]*/gateway/github-user-access-enabled", row["name"])):
            raise ValueError("Invalid retained personal GitHub access parameter")
        # Older releases omitted this output. A targeted setting change can also
        # leave it stale; the exact original parameter owner retains either choice.
        return {INPUT: row["value"] == "true"}
    return {INPUT: saved[INPUT]} if INPUT in saved else {}


def from_show(document):
    """Accept only state output and the exact root Terraform parameter owner."""
    if not isinstance(document, dict) or document.get("format_version") != "1.0":
        raise ValueError("Invalid personal GitHub access owner state")
    if "values" not in document:
        if set(document) != {"format_version"}:
            raise ValueError("Invalid personal GitHub access owner state")
        return {}
    values = document["values"]
    resources = []
    for resource in values.get("root_module", {}).get("resources", []):
        if resource.get("address") != ADDRESS:
            continue
        if resource.get("mode") != "managed" or resource.get("type") != "aws_ssm_parameter":
            raise ValueError("Invalid personal GitHub access owner state")
        resources.append({"mode": "managed", "type": "aws_ssm_parameter", "name": INPUT,
                          "instances": [{"attributes": resource["values"]}]})
    return {"outputs": values.get("outputs", {}), "resources": resources}


if __name__ == "__main__":
    try:
        print(json.dumps(retained_settings(from_show(json.load(sys.stdin)))))
    except (ValueError, TypeError, KeyError, AttributeError):
        raise SystemExit("Cannot retain personal GitHub access; review its original Terraform owner and selection.") from None
