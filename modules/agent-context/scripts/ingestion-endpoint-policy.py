#!/usr/bin/env python3
"""Render narrow TLS egress to STS/SQS interface endpoints in this EKS VPC.

The content worker still has no AWS identity. This permits the trusted admission
container to reach AWS through private DNS without opening VPC subnet access.
Run again on endpoint replacement; API discovery failures must abort deployment.
"""

import argparse
import ipaddress
import json

import boto3


def render(eks, ec2, cluster, region, namespace):
    vpc = eks.describe_cluster(name=cluster)["cluster"]["resourcesVpcConfig"]["vpcId"]
    services = [f"com.amazonaws.{region}.{name}" for name in ("sts", "sqs")]
    endpoints = []
    for page in ec2.get_paginator("describe_vpc_endpoints").paginate(
        Filters=[
            {"Name": "vpc-id", "Values": [vpc]},
            {"Name": "service-name", "Values": services},
        ]
    ):
        endpoints.extend(page["VpcEndpoints"])
    ids = set()
    for endpoint in endpoints:
        if endpoint["VpcId"] != vpc or endpoint["ServiceName"] not in services:
            raise ValueError("Endpoint does not match the target VPC and services")
        if endpoint["VpcEndpointType"] != "Interface" or endpoint["State"] != "available":
            raise ValueError("AWS interface endpoint is not ready")
        ids.update(endpoint["NetworkInterfaceIds"])
    addresses = set()
    if ids:
        interfaces = ec2.describe_network_interfaces(NetworkInterfaceIds=sorted(ids))[
            "NetworkInterfaces"
        ]
        if {item["NetworkInterfaceId"] for item in interfaces} != ids:
            raise ValueError("Incomplete endpoint interface discovery")
        for interface in interfaces:
            if interface["VpcId"] != vpc:
                raise ValueError("Endpoint interface is in another VPC")
            address = ipaddress.IPv4Address(interface["PrivateIpAddress"])
            if not address.is_private or address.is_loopback or address.is_link_local:
                raise ValueError("Invalid endpoint private address")
            addresses.add(str(address) + "/32")
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "ingestion-aws-endpoints", "namespace": namespace},
        "spec": {
            "podSelector": {
                "matchLabels": {"app": "ingestion-worker", "adp.io/ingestion-isolation": "v1"}
            },
            "policyTypes": ["Egress"],
            "egress": [
                {
                    "to": [{"ipBlock": {"cidr": address}} for address in sorted(addresses)],
                    "ports": [{"protocol": "TCP", "port": 443}],
                }
            ]
            if addresses
            else [],
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--namespace", required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            render(
                boto3.client("eks", region_name=args.region),
                boto3.client("ec2", region_name=args.region),
                args.cluster,
                args.region,
                args.namespace,
            ),
            indent=2,
        )
    )
