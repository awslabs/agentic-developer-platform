#!/usr/bin/env python3
"""Read-only check of a saved, additive hybrid API return-route plan.

Run after planning and again immediately before applying the same saved plan.
This checker never creates/imports routes or changes the existing state owner.
"""

import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import subprocess


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_drift(plan):
    """The separately owned ENI attachment also appears as computed ENI data."""
    changes = {
        item["address"]: item["change"] for item in plan.get("resource_changes", [])
    }
    for item in plan.get("resource_drift", []):
        change = item["change"]
        before, after = change.get("before", {}), change.get("after", {})
        attachment = changes.get(
            "aws_network_interface_attachment.hybrid_gateway[0]", {}
        )
        eni = changes.get("aws_network_interface.hybrid_gateway[0]", {})
        owned = attachment.get("after", {})
        require(
            item["address"] == "aws_network_interface.hybrid_gateway[0]"
            and change["actions"] == ["update"]
            and attachment.get("actions") == ["no-op"]
            and attachment.get("before") == owned
            and eni.get("actions") == ["no-op"]
            and eni.get("after") == after
            and before.get("attachment") == []
            and {k: v for k, v in before.items() if k != "attachment"}
            == {k: v for k, v in after.items() if k != "attachment"}
            and owned.get("network_interface_id") == after.get("id")
            and owned.get("status") == "attached"
            and after.get("attachment")
            == [
                {
                    "attachment_id": owned.get("attachment_id"),
                    "device_index": owned.get("device_index"),
                    "instance": owned.get("instance_id"),
                    "network_card_index": owned.get("network_card_index"),
                }
            ],
            "Review existing state drift separately",
        )


def check(inputs, plan, cluster, eni, tables):
    config = inputs["hybrid_api_return_routes"]
    require(
        set(config) == {"gateway_eni_id", "route_table_ids", "tunnel_cidrs"},
        "Invalid route configuration",
    )
    table_ids, cidrs = config["route_table_ids"], config["tunnel_cidrs"]
    for values, pattern in ((table_ids, r"rtb-[a-f0-9]{17}"), (cidrs, None)):
        require(
            isinstance(values, list)
            and 1 <= len(values) <= 16
            and len(values) == len(set(values)),
            "Select distinct bounded route inputs",
        )
        if pattern:
            require(
                all(isinstance(v, str) and re.fullmatch(pattern, v) for v in values),
                "Invalid route table identity",
            )
    for cidr in cidrs:
        network = ipaddress.ip_network(cidr, strict=True)
        require(
            network.version == 4 and network.prefixlen == 32,
            "Only explicit IPv4 /32 routes are permitted",
        )
        require(
            any(
                network.subnet_of(ipaddress.ip_network(private))
                for private in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ),
            "Tunnel addresses must be RFC1918",
        )
    require(
        re.fullmatch(r"eni-[a-f0-9]{17}", config["gateway_eni_id"]),
        "Invalid gateway ENI",
    )
    require(
        cluster["arn"]
        == f"arn:aws:eks:{inputs['region']}:{inputs['account_id']}:cluster/{inputs['cluster_name']}",
        "Cluster identity changed",
    )
    vpc = cluster["resourcesVpcConfig"]["vpcId"]
    require(
        eni["NetworkInterfaceId"] == config["gateway_eni_id"]
        and eni["OwnerId"] == inputs["account_id"]
        and eni["VpcId"] == vpc,
        "Gateway ENI identity changed",
    )
    require(
        eni.get("Status") == "in-use"
        and eni.get("SourceDestCheck") is False
        and eni.get("Attachment", {}).get("Status") == "attached"
        and eni["Attachment"]["InstanceId"]
        == inputs["hybrid_execution"]["gateway_instance_id"],
        "Gateway attachment or forwarding changed",
    )
    selected = {}
    for subnet in cluster["resourcesVpcConfig"]["subnetIds"]:
        matches = [
            t
            for t in tables
            if t["VpcId"] == vpc
            and any(a.get("SubnetId") == subnet for a in t["Associations"])
        ]
        if not matches:
            matches = [
                t
                for t in tables
                if t["VpcId"] == vpc and any(a.get("Main") for a in t["Associations"])
            ]
        require(len(matches) == 1, "API subnet route table is ambiguous or unavailable")
        selected[matches[0]["RouteTableId"]] = matches[0]
    require(
        set(selected) == set(table_ids),
        "Select exactly the current EKS API subnet route tables",
    )
    for key in (
        "hybrid_api_return_routes",
        "hybrid_execution",
        "account_id",
        "region",
        "cluster_name",
    ):
        require(
            plan.get("variables", {}).get(key, {}).get("value") == inputs[key],
            "Saved plan inputs differ from reviewed inputs",
        )
    require(
        not plan.get("errored", False) and not plan.get("deferred_changes"),
        "Plan is incomplete",
    )
    check_drift(plan)
    expected = {
        "aws_route.hybrid_api_return[" + json.dumps(table + "|" + cidr) + "]": (
            table,
            cidr,
        )
        for table in table_ids
        for cidr in cidrs
    }
    seen = set()
    for item in plan.get("resource_changes", []):
        if item.get("mode") == "data":
            continue
        address, change = item["address"], item["change"]
        if address not in expected:
            require(
                change["actions"] == ["no-op"], "Plan changes an unrelated resource"
            )
            continue
        require(
            address not in seen and change["actions"] in (["create"], ["no-op"]),
            "Return-route replacement, update or deletion is not permitted",
        )
        seen.add(address)
        table, cidr = expected[address]
        after = change.get("after", {})
        require(
            after.get("route_table_id") == table
            and after.get("destination_cidr_block") == cidr
            and after.get("network_interface_id") == config["gateway_eni_id"],
            "Route target differs from reviewed scope",
        )
        routes = [
            r
            for r in selected[table]["Routes"]
            if r.get("DestinationCidrBlock") == cidr
        ]
        if change["actions"] == ["create"]:
            require(
                change.get("before") is None and not routes,
                "Exact route already exists outside this state; do not overwrite or import it",
            )
        else:
            require(
                change.get("before") == after
                and len(routes) == 1
                and routes[0].get("NetworkInterfaceId") == config["gateway_eni_id"]
                and routes[0].get("State") == "active",
                "Retained route or live target changed",
            )
    require(seen == set(expected), "Saved plan omits a selected return route")
    return {
        "route_count": len(expected),
        "route_tables": sorted(selected),
        "tunnel_cidrs": sorted(cidrs),
        "gateway_eni_id": config["gateway_eni_id"],
    }


def main():
    import boto3

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()
    inputs = json.loads(args.inputs.read_text())
    plan_bytes = args.plan.read_bytes()
    plan = json.loads(
        subprocess.run(
            ["terraform", "show", "-json", str(args.plan.resolve())],
            capture_output=True,
            check=True,
            text=True,
        ).stdout
    )
    session = boto3.Session(
        profile_name=inputs["operator_profile"], region_name=inputs["region"]
    )
    credentials = session.client("sts").assume_role(
        RoleArn=inputs["operator_role_arn"],
        RoleSessionName="superplane-hybrid-route-read",
    )["Credentials"]
    session = boto3.Session(
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
        region_name=inputs["region"],
    )
    require(
        session.client("sts").get_caller_identity()["Account"] == inputs["account_id"],
        "Operator account differs",
    )
    cluster = session.client("eks").describe_cluster(name=inputs["cluster_name"])[
        "cluster"
    ]
    ec2 = session.client("ec2")
    eni = ec2.describe_network_interfaces(
        NetworkInterfaceIds=[inputs["hybrid_api_return_routes"]["gateway_eni_id"]]
    )["NetworkInterfaces"][0]
    tables = [
        table
        for page in ec2.get_paginator("describe_route_tables").paginate(
            Filters=[
                {"Name": "vpc-id", "Values": [cluster["resourcesVpcConfig"]["vpcId"]]}
            ]
        )
        for table in page["RouteTables"]
    ]
    result = check(inputs, plan, cluster, eni, tables)
    require(
        args.plan.read_bytes() == plan_bytes, "Saved plan changed during verification"
    )
    print(
        json.dumps(
            {
                "read_only": True,
                "plan_sha256": hashlib.sha256(plan_bytes).hexdigest(),
                **result,
            }
        )
    )


if __name__ == "__main__":
    main()
