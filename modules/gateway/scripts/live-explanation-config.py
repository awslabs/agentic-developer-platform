#!/usr/bin/env python3
"""Resolve live-read defaults from the target account without changing settings.

SSM overrides remain authoritative. Only an absent parameter selects a default;
failed reads never become enablement or a wider listener destination allowlist.
"""

import argparse
import ipaddress
import json
import re
import subprocess
import sys


def aws(region, *args):
    result = subprocess.run(
        ["aws", *args, "--region", region, "--output", "json"],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode:
        if args[:2] == ("ssm", "get-parameter") and "(ParameterNotFound)" in result.stderr:
            return None
        raise RuntimeError("Live explanation configuration read failed")
    return json.loads(result.stdout)


def parameter(environment, region, suffix):
    name = f"/adp/{environment}/gateway/{suffix}"
    response = aws(region, "ssm", "get-parameter", "--name", name)
    if response is None:
        return None
    value = response.get("Parameter", {})
    if value.get("Name") != name or not isinstance(value.get("Value"), str):
        raise ValueError("Invalid live explanation parameter response")
    return value["Value"]


def feature(environment, region):
    value = parameter(environment, region, "feature-agent-explanations")
    if value is None:
        return "true"
    if value not in {"true", "false"}:
        raise ValueError("feature-agent-explanations must be true or false")
    return value


def cidrs(environment, region, account, cluster):
    configured = parameter(environment, region, "agent-control-cluster-pod-cidrs")
    if configured is not None:
        # An explicitly cleared allowlist remains closed. Never replace an
        # operator's narrower range with the surrounding VPC during an upgrade.
        if not configured.strip():
            return ""
        values = [part.strip() for part in configured.split(",")]
        for value in values:
            ipaddress.ip_network(value, strict=True)
        return ",".join(values)

    response = aws(region, "eks", "describe-cluster", "--name", cluster)
    observed = response.get("cluster", {})
    expected = f"arn:aws:eks:{region}:{account}:cluster/{cluster}"
    if observed.get("arn") != expected:
        raise ValueError("Listener cluster does not belong to the deployment target")
    vpc_id = observed.get("resourcesVpcConfig", {}).get("vpcId", "")
    if not re.fullmatch(r"vpc-[0-9a-f]+", vpc_id):
        raise ValueError("Listener cluster has no verified VPC")
    vpcs = aws(region, "ec2", "describe-vpcs", "--vpc-ids", vpc_id).get("Vpcs", [])
    if len(vpcs) != 1 or vpcs[0].get("VpcId") != vpc_id or vpcs[0].get("OwnerId") != account:
        raise ValueError("Listener VPC does not belong to the deployment target")
    # ADP's IPv4 VPC CNI allocates pod addresses from associated VPC ranges,
    # including secondary ranges. The EKS service CIDR is not a pod range.
    ranges = {
        item["CidrBlock"] for item in vpcs[0].get("CidrBlockAssociationSet", [])
        if item.get("CidrBlockState", {}).get("State") == "associated"
    }
    if not ranges:
        raise ValueError("Listener VPC has no associated IPv4 ranges")
    networks = [ipaddress.ip_network(value, strict=True) for value in ranges]
    if any(network.version != 4 or network.is_global or network.is_loopback
           or network.is_link_local or network.is_multicast or network.is_reserved
           or network.prefixlen == 0 for network in networks):
        raise ValueError("Listener VPC has an unsupported pod range")
    return ",".join(str(network) for network in sorted(networks))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("setting", choices=("feature", "cidrs"))
    parser.add_argument("--environment", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--account")
    parser.add_argument("--cluster")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]*", args.environment):
        parser.error("Invalid deployment environment")
    if args.setting == "cidrs" and (
        not re.fullmatch(r"[0-9]{12}", args.account or "") or not args.cluster
    ):
        parser.error("CIDR discovery requires the target account and cluster")
    try:
        value = feature(args.environment, args.region) if args.setting == "feature" else cidrs(
            args.environment, args.region, args.account, args.cluster,
        )
        print(value)
    except (RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # Do not include raw AWS diagnostics or configuration values.
        print(f"Cannot resolve live explanation {args.setting}: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
