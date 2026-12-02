import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "cluster_dns", ROOT / "scripts/ingestion-cluster-dns.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def cluster(family="ipv4", cidr="172.20.0.0/16"):
    return {
        "name": "target",
        "status": "ACTIVE",
        "kubernetesNetworkConfig": {
            "ipFamily": family,
            "serviceIpv4Cidr" if family == "ipv4" else "serviceIpv6Cidr": cidr,
        },
    }


@pytest.mark.parametrize(
    "family,cidr,expected",
    [
        ("ipv4", "172.20.0.0/16", "172.20.0.10/32"),
        ("ipv4", "10.100.0.0/16", "10.100.0.10/32"),
        ("ipv6", "fd00:1234::/108", "fd00:1234::a/128"),
    ],
)
def test_target_cluster_resolver_only(family, cidr, expected):
    assert MODULE.resolver_cidr(cluster(family, cidr), "target") == expected


@pytest.mark.parametrize(
    "family,cidr",
    [
        ("ipv4", "0.0.0.0/0"),
        ("ipv4", "127.0.0.0/8"),
        ("ipv4", "169.254.0.0/16"),
        ("ipv4", "224.0.0.0/4"),
        ("ipv4", "172.20.0.0/30"),
        ("ipv4", "fd00::/108"),
        ("ipv6", "172.20.0.0/16"),
        ("other", "172.20.0.0/16"),
        ("ipv4", "172.20.1.3/16"),
        ("ipv4", "bad"),
    ],
)
def test_invalid_network_fails_closed(family, cidr):
    with pytest.raises(ValueError):
        MODULE.resolver_cidr(cluster(family, cidr), "target")


def test_wrong_or_unready_cluster_fails_closed():
    with pytest.raises(ValueError):
        MODULE.resolver_cidr(cluster(), "other")
    document = cluster()
    document["status"] = "CREATING"
    with pytest.raises(ValueError):
        MODULE.resolver_cidr(document, "target")
    with pytest.raises(KeyError):
        MODULE.resolver_cidr({"name": "target", "status": "ACTIVE"}, "target")


def test_rendered_policy_preserves_isolation_and_coredns(tmp_path):
    aws = tmp_path / "aws"
    aws.write_text("#!/bin/sh\nprintf '%s\\n' '" + json.dumps({"cluster": cluster()}) + "'\n")
    aws.chmod(0o755)
    document = yaml.safe_load(
        subprocess.check_output(
            [
                "bash",
                "-c",
                'set -euo pipefail; source "$1/scripts/_common.sh"; '
                'export INGESTION_CLUSTER_DNS_CIDR=$(python3 "$1/scripts/ingestion-cluster-dns.py" '
                '--cluster target --region us-east-1); template_file "$1/manifests/ingestion-networkpolicy.yaml"',
                "fixture",
                str(ROOT),
            ],
            env={
                **os.environ,
                "PATH": str(tmp_path) + ":" + os.environ["PATH"],
                "NAMESPACE": "agent-context",
            },
            text=True,
        )
    )
    spec = document["spec"]
    dns = spec["egress"][0]
    assert dns["ports"] == [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]
    assert dns["to"] == [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
        },
        {"ipBlock": {"cidr": "172.20.0.10/32"}},
    ]
    assert spec["ingress"] == []
    assert spec["podSelector"]["matchLabels"] == {
        "app": "ingestion-worker",
        "adp.io/ingestion-isolation": "v1",
    }
    assert {port["port"] for rule in spec["egress"][1:] for port in rule["ports"]} == {
        8080,
        8001,
        4000,
        4317,
        4318,
        443,
    }


def test_dns_discovery_failure_emits_no_cidr(tmp_path):
    aws = tmp_path / "aws"
    aws.write_text("#!/bin/sh\nexit 1\n")
    aws.chmod(0o755)
    result = subprocess.run(
        [
            "python3",
            str(ROOT / "scripts/ingestion-cluster-dns.py"),
            "--cluster",
            "target",
            "--region",
            "us-east-1",
        ],
        env={**os.environ, "PATH": str(tmp_path) + ":" + os.environ["PATH"]},
        capture_output=True,
    )
    assert result.returncode != 0 and not result.stdout
