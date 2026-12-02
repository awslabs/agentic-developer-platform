#!/usr/bin/env python3
"""Retain the gateway Crew edge and select it for an optional Dev Box install."""

import argparse
import json
from pathlib import Path
import re

FIELDS = ("crew_dashboard_enabled", "crew_dashboard_edge", "crew_dashboard_hostname", "crew_dashboard_zone_id")


def configuration(path, names=FIELDS):
    if path.suffix == ".json":
        values = json.loads(path.read_text())
        if not isinstance(values, dict):
            raise ValueError("Invalid Crew configuration")
        return {key: values[key] for key in names if key in values}
    result = {}
    for name in names:
        lines = re.findall(rf"^\s*{re.escape(name)}\s*=\s*(.*?)\s*(?:#.*|//.*)?$", path.read_text(), re.M)
        if len(lines) > 1:
            raise ValueError(f"Ambiguous {name}")
        if lines:
            try:
                result[name] = json.loads(lines[0])
            except ValueError:
                raise ValueError(f"{name} must be a literal JSON scalar") from None
    return result


def validate(values):
    if "crew_dashboard_enabled" in values and type(values["crew_dashboard_enabled"]) is not bool:
        raise ValueError("crew_dashboard_enabled must be boolean")
    if "crew_dashboard_edge" in values and values["crew_dashboard_edge"] not in ("alb", "cloudfront"):
        raise ValueError("Invalid retained Crew edge mode")
    for key in FIELDS[2:]:
        if key in values and not isinstance(values[key], str):
            raise ValueError(f"Invalid retained {key}")
    return values


def retained_settings(state):
    saved = state.get("outputs", {}).get("release_configuration", {}).get("value", {})
    if not isinstance(saved, dict):
        raise ValueError("Invalid retained Crew configuration")
    result = validate({key: saved[key] for key in FIELDS if key in saved})

    def owned(kind, name):
        found = [instance["attributes"] for resource in state.get("resources", [])
                 if resource.get("mode") == "managed" and not resource.get("module")
                 and resource.get("type") == kind and resource.get("name") == name
                 for instance in resource.get("instances", [])]
        if len(found) > 1:
            raise ValueError("Ambiguous retained Crew edge ownership")
        return found

    cloudfront = owned("aws_cloudfront_distribution", "crew_dashboard")
    certificate = owned("aws_acm_certificate", "crew_dashboard")
    record = owned("aws_route53_record", "crew_dashboard")
    if cloudfront and (certificate or record):
        raise ValueError("Multiple retained Crew edge modes")
    if cloudfront:
        inferred = dict(crew_dashboard_enabled=True, crew_dashboard_edge="cloudfront",
                        crew_dashboard_hostname="", crew_dashboard_zone_id="")
        result = {**inferred, **result}
    elif certificate or record:
        zone = record or owned("aws_route53_record", "crew_dashboard_validation")
        hostname = certificate[0].get("domain_name") if certificate else record[0].get("name", "").rstrip(".")
        if not hostname or not zone or not zone[0].get("zone_id"):
            if not all(result.get(key) for key in FIELDS[2:]):
                raise ValueError("Retained ALB Crew edge needs its original hostname and zone")
        inferred = dict(crew_dashboard_enabled=True, crew_dashboard_edge="alb",
                        crew_dashboard_hostname=hostname or result.get("crew_dashboard_hostname"),
                        crew_dashboard_zone_id=zone[0]["zone_id"] if zone else result.get("crew_dashboard_zone_id"))
        result = {**inferred, **result}
    if "crew_dashboard_enabled" not in result:
        flag = owned("aws_ssm_parameter", "feature_crew_dashboard")
        if flag:
            if flag[0].get("value") not in ("true", "false"):
                raise ValueError("Invalid retained Crew feature flag")
            result["crew_dashboard_enabled"] = flag[0]["value"] == "true"
    return validate(result)


def select(values):
    values = validate({key: values[key] for key in FIELDS if key in values})
    hostname, zone = values.get("crew_dashboard_hostname", ""), values.get("crew_dashboard_zone_id", "")
    if bool(hostname) != bool(zone):
        raise ValueError("ALB Crew hosting needs both hostname and zone")
    # A target's existing edge wins. First-time Dev Box needs no customer DNS:
    # use the already implemented CloudFront edge over the gateway VPC origin.
    edge = values.get("crew_dashboard_edge", "alb" if hostname else "cloudfront")
    if not values.get("crew_dashboard_enabled") and not hostname:
        edge = "cloudfront"
    if edge == "alb" and not hostname:
        raise ValueError("Enabled ALB Crew edge has no hostname and zone")
    if edge == "cloudfront" and hostname:
        raise ValueError("CloudFront Crew edge must not replace a configured hostname")
    return dict(crew_dashboard_enabled=True, crew_dashboard_edge=edge,
                crew_dashboard_hostname=hostname, crew_dashboard_zone_id=zone)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requested", type=Path, help="Read dashboard_enabled from Dev Box foundation inputs")
    parser.add_argument("--var-file", type=Path)
    parser.add_argument("--preserved", type=Path)
    args = parser.parse_args()
    try:
        if args.requested:
            value = configuration(args.requested, ("dashboard_enabled",)).get("dashboard_enabled", False)
            if type(value) is not bool:
                raise ValueError("dashboard_enabled must be boolean")
            print(str(value).lower())
        else:
            if args.var_file is None:
                raise ValueError("Gateway input file is required")
            values = json.loads(args.preserved.read_text()) if args.preserved else configuration(args.var_file)
            selected = select(values)
            if args.preserved:
                args.preserved.write_text(json.dumps({**values, **selected}, indent=2) + "\n")
                args.preserved.chmod(0o600)
            print(selected["crew_dashboard_edge"])
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.exit(2, f"Crew dashboard configuration: {error}\n")


if __name__ == "__main__":
    main()
