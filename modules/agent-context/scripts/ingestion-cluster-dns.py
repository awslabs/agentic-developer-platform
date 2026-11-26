#!/usr/bin/env python3
"""Resolve the exact EKS service DNS address for isolated ingestion workers.

EKS uses service-network address ten for cluster DNS, including Auto Mode's
managed DNS, which has no kube-dns pods for a NetworkPolicy selector to match.
Read the target cluster instead of accepting an arbitrary egress CIDR override.
The existing CoreDNS selector remains necessary on clusters using pod DNS.
"""

import argparse
import ipaddress
import json
import subprocess


def resolver_cidr(cluster, expected_name):
    if cluster.get("name") != expected_name or cluster.get("status") != "ACTIVE":
        raise ValueError("DNS discovery requires the active target EKS cluster")
    config = cluster["kubernetesNetworkConfig"]
    family = config["ipFamily"]
    if family not in {"ipv4", "ipv6"}:
        raise ValueError("Unsupported EKS service address family")
    network = ipaddress.ip_network(
        config["serviceIpv4Cidr" if family == "ipv4" else "serviceIpv6Cidr"]
    )
    if network.version != (4 if family == "ipv4" else 6) or not (
        12 <= network.prefixlen <= 24 if family == "ipv4" else network.prefixlen == 108
    ):
        raise ValueError("Invalid EKS service network")
    address = network[10]
    if (
        address.is_unspecified
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
    ):
        raise ValueError("Invalid EKS DNS address")
    return f"{address}/{address.max_prefixlen}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--region", required=True)
    args = parser.parse_args()
    document = json.loads(
        subprocess.check_output(
            [
                "aws",
                "eks",
                "describe-cluster",
                "--name",
                args.cluster,
                "--region",
                args.region,
                "--output",
                "json",
            ],
            text=True,
        )
    )
    print(resolver_cidr(document["cluster"], args.cluster))
