#!/usr/bin/env python3
"""Preserve original gateway rule indexes when ELB changes its response order."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


MODULE = "module.api_gateway[0]"


def groups(value, *, empty=False):
    if (not isinstance(value, list) or (not value and not empty) or len(value) > 16
            or any(not isinstance(item, str) or not re.fullmatch(r"sg-[0-9a-f]+", item) for item in value)
            or len(set(value)) != len(value)):
        raise ValueError("Invalid ALB security-group attachment list")
    return value


def instances(state, kind, name, module=MODULE):
    return [instance for resource in state.get("resources", [])
            if resource.get("mode") == "managed" and resource.get("type") == kind
            and resource.get("name") == name and resource.get("module") == module
            for instance in resource.get("instances", [])]


def original_alb(state, plane):
    apis = instances(state, "aws_api_gateway_rest_api", "main")
    if len(apis) != 1:
        raise ValueError("Original gateway API binding is missing or ambiguous")
    body = json.loads(apis[0]["attributes"]["body"])
    route = "/{proxy+}" if plane == "edge" else "/internal/{proxy+}"
    return body["paths"][route]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"]["integrationTarget"]


def stable_order(state, arn, discovered, plane="edge", edge_groups=None):
    """Retain native count/key indexes; changed membership needs a reviewed plan.

    Old releases lack saved ALB inputs. Their original count-indexed rule state
    is authoritative. New releases also retain the full list, including the
    controller frontend that no longer has a Terraform rule.
    """
    discovered = groups(discovered)
    edge_groups = groups(edge_groups or [], empty=True)
    rule_name = "alb_from_vpc_link" if plane == "edge" else "internal_plane_alb_from_vpc_link"
    rows = instances(state, "aws_security_group_rule", rule_name)
    source = instances(state, "aws_security_group", "vpc_link")
    indexed = {}
    for row in rows:
        key = row.get("index_key")
        if isinstance(key, bool) or not re.fullmatch(r"(?:0|[1-9][0-9]*)", str(key)) or not 0 <= int(key) < 16:
            raise ValueError("Unrecognized original gateway rule index")
        index = int(key)
        attrs = row["attributes"]
        if (index in indexed or len(source) != 1 or row.get("deposed")
                or not attrs.get("id") or not attrs.get("security_group_rule_id")
                or attrs.get("source_security_group_id") != source[0]["attributes"]["id"]
                or attrs.get("type") != "ingress" or attrs.get("protocol") != "tcp"
                or attrs.get("from_port") != 80 or attrs.get("to_port") != 80):
            raise ValueError("Ambiguous or changed original gateway ingress ownership")
        indexed[index] = attrs["security_group_id"]
    if len(set(indexed.values())) != len(indexed):
        raise ValueError("Duplicate original gateway rule destinations")
    if indexed and original_alb(state, plane) != arn:
        raise ValueError("Discovered ALB differs from the original gateway integration")

    saved = state.get("outputs", {}).get("release_configuration", {}).get("value", {})
    if not isinstance(saved, dict):
        raise ValueError("Invalid retained gateway release configuration")
    list_key = "alb_security_group_ids" if plane == "edge" else "internal_plane_alb_security_group_ids"
    arn_key = "internal_alb_arn" if plane == "edge" else "internal_plane_alb_arn"
    retained = saved.get(list_key)
    if retained:
        retained = groups(retained)
        if saved.get(arn_key) != arn or set(retained) != set(discovered):
            raise ValueError("ALB identity or attachment membership changed; a reviewed migration is required")
        effective = retained if plane == "edge" else [group for group in retained if group not in edge_groups]
        if any(index >= len(effective) or effective[index] != group for index, group in indexed.items()):
            raise ValueError("Retained ALB configuration conflicts with original native rule indexes")
        return retained
    if indexed:
        if sorted(indexed) != list(range(len(indexed))):
            raise ValueError("Original rule indexes contain holes without retained ALB configuration")
        retained = [indexed[index] for index in range(len(indexed))]
        effective = discovered if plane == "edge" else [group for group in discovered if group not in edge_groups]
        if set(retained) != set(effective):
            raise ValueError("ALB attachment membership changed; a reviewed migration is required")
        # Shared edge SGs have no internal-plane count index. Keep every unique
        # original index first and append shared groups in stable edge order.
        return retained if plane == "edge" else retained + [group for group in edge_groups if group in discovered]
    # No original ingress ownership exists. A previously saved empty first-pass
    # list is normal: the ALB is materialized only after gateway pod deployment.
    # Do not infer fresh ownership from an incomplete state carrying old egress.
    if source and any(rule.get("security_groups") for rule in source[0]["attributes"].get("egress", [])
                      if ("internal-plane" in rule.get("description", "")) == (plane == "internal")):
        raise ValueError("Existing gateway egress has no original ingress ordering evidence")
    return sorted(discovered)


def read_state(arn, environment, region):
    match = re.fullmatch(r"arn:aws:elasticloadbalancing:([^:]+):(\d{12}):loadbalancer/app/[^/]+/[^/]+", arn)
    if not match or match[1] != region or not re.fullmatch(r"[a-z][a-z0-9-]*", environment):
        raise ValueError("Invalid target ALB or environment")
    identity = subprocess.run(["aws", "sts", "get-caller-identity", "--region", region, "--output", "json"],
                              capture_output=True, text=True, check=True)
    if json.loads(identity.stdout)["Account"] != match[2]:
        raise ValueError("AWS identity differs from the discovered ALB account")
    with tempfile.TemporaryDirectory(prefix="adp-alb-state-") as directory:
        path = Path(directory) / "gateway.json"
        result = subprocess.run(["aws", "s3api", "get-object", "--bucket", f"adp-terraform-state-{match[2]}",
                                 "--key", f"{environment}/modules/gateway/terraform.tfstate", "--region", region,
                                 str(path)], capture_output=True, text=True)
        if result.returncode:
            if "(NoSuchKey)" in result.stderr:
                return {}
            raise ValueError("Cannot read original gateway state; refusing to infer fresh ALB ownership")
        return json.loads(path.read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arn", required=True)
    parser.add_argument("--groups", required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--plane", choices=("edge", "internal"), default="edge")
    parser.add_argument("--edge-groups", default="[]")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        state = read_state(args.arn, args.environment, args.region)
        result = stable_order(state, args.arn, json.loads(args.groups), args.plane, json.loads(args.edge_groups))
    except (ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # State may contain credentials; never print its contents or CLI output.
        parser.exit(1, f"Cannot preserve ALB rule ordering: {type(error).__name__}: "
                    + (str(error) if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError)
                       else "invalid or unavailable original state") + "\n")
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
