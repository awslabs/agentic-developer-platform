"""Closed public inputs for the ported hybrid scripts; no activation in plans."""

import base64
import hashlib
import ipaddress
import json
import re
import shlex

from harness_jobs.identity import OperationRefused


def validate(value, node_count, cluster_arn):
    try:
        account = cluster_arn.split(":")[4]
        if (
            not isinstance(value, dict)
            or set(value) - {"private_api_dns", "remote_pod_cidr"}
            != {
                "version",
                "role_arn",
                "role_id",
                "trust_sha256",
                "nodeadm_version",
                "nodeadm_sha256",
                "kubernetes_version",
                "wireguard_version",
                "nvidia_toolkit_version",
                "gateway",
                "nodes",
                "allowed_cidrs",
                "eks_remote_node_cidrs",
                "nodeadm_validation_skips",
            }
            or value["version"] != 1
        ):
            raise ValueError()
        if "private_api_dns" in value and type(value["private_api_dns"]) is not bool:
            raise ValueError()
        if "remote_pod_cidr" in value:
            pod = ipaddress.IPv4Network(value["remote_pod_cidr"])
            if not 16 <= pod.prefixlen <= 28 or not any(
                pod.subnet_of(ipaddress.IPv4Network(c))
                for c in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ):
                raise ValueError()
        patterns = {
            "role_arn": rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_-]{{1,64}}",
            "role_id": r"AROA[A-Z0-9]{16,32}",
            "trust_sha256": r"[0-9a-f]{64}",
            "nodeadm_sha256": r"[0-9a-f]{64}",
            "nodeadm_version": r"v[0-9]+\.[0-9]+\.[0-9]+",
            "kubernetes_version": r"1\.[0-9]{2}",
            "wireguard_version": r"[0-9][A-Za-z0-9.+:~\-]{1,64}",
            "nvidia_toolkit_version": r"[0-9][A-Za-z0-9.+:~\-]{1,64}",
        }
        if any(
            not isinstance(value[k], str) or not re.fullmatch(p, value[k])
            for k, p in patterns.items()
        ):
            raise ValueError()
        gateway = value["gateway"]
        if set(gateway) != {
            "instance_id",
            "eni_id",
            "eni_mac",
            "vpc_cidr",
            "endpoint",
            "public_key",
            "tunnel_ip",
            "port",
        }:
            raise ValueError()
        if (
            not re.fullmatch(r"i-[0-9a-f]{17}", gateway["instance_id"])
            or not re.fullmatch(r"eni-[0-9a-f]{17}", gateway["eni_id"])
            or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", gateway["eni_mac"])
        ):
            raise ValueError()
        vpc = ipaddress.IPv4Network(gateway["vpc_cidr"])
        if "remote_pod_cidr" in value and pod.overlaps(vpc):
            raise ValueError()
        for k in ("endpoint", "tunnel_ip"):
            ipaddress.IPv4Address(gateway[k])
        if (
            len(base64.b64decode(gateway["public_key"], validate=True)) != 32
            or type(gateway["port"]) is not int
            or not 1 <= gateway["port"] <= 65535
        ):
            raise ValueError()
        nodes = value["nodes"]
        if (
            not isinstance(nodes, list)
            or len(nodes) != node_count
            or any(
                set(n)
                not in (
                    {"gateway_vpc_ip", "node_tunnel_ip"},
                    {"gateway_vpc_ip", "node_tunnel_ip", "gateway_interface"},
                )
                for n in nodes
            )
        ):
            raise ValueError()
        for node in nodes:
            interface = node.get("gateway_interface")
            if interface is not None and (
                not isinstance(interface, dict)
                or set(interface) != {"eni_id", "eni_mac"}
                or not re.fullmatch(r"eni-[0-9a-f]{17}", interface["eni_id"])
                or not re.fullmatch(
                    r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", interface["eni_mac"]
                )
            ):
                raise ValueError()
        if any(
            ipaddress.IPv4Address(n["gateway_vpc_ip"]) not in vpc for n in nodes
        ) or any(
            ipaddress.IPv4Address(n["node_tunnel_ip"])
            == ipaddress.IPv4Address(gateway["tunnel_ip"])
            for n in nodes
        ):
            raise ValueError()
        if any(
            len({n[k] for n in nodes}) != node_count
            for k in ("gateway_vpc_ip", "node_tunnel_ip")
        ):
            raise ValueError()
        for k in ("allowed_cidrs", "eks_remote_node_cidrs"):
            if not isinstance(value[k], list) or not 1 <= len(value[k]) <= 8:
                raise ValueError()
            for cidr in value[k]:
                if ipaddress.IPv4Network(cidr).prefixlen < 8:
                    raise ValueError()
        if "remote_pod_cidr" in value and any(
            pod.overlaps(ipaddress.IPv4Network(c))
            for c in value["eks_remote_node_cidrs"]
        ):
            raise ValueError()
        skips = value["nodeadm_validation_skips"]
        if (
            not isinstance(skips, list)
            or len(set(skips)) != len(skips)
            or set(skips) - {"cni-validation", "node-ip-validation"}
        ):
            raise ValueError()
        if len(json.dumps(value, sort_keys=True, separators=(",", ":"))) > 2000:
            raise ValueError()
        return value
    except (ValueError, TypeError, KeyError, AttributeError):
        raise OperationRefused("approved Nebius hybrid inputs are invalid") from None


def steps(
    org_id, workspace_id, allocation_id, count, *, provider="nebius", teardown=False
):
    if provider not in {"aws", "nebius"}:
        raise OperationRefused("unsupported hybrid compute provider")
    name = (
        "sp-"
        + hashlib.sha256(
            json.dumps([org_id, workspace_id, allocation_id]).encode()
        ).hexdigest()[:32]
    )
    actions = [(provider, "launch")]
    for i in range(count):
        actions.extend(
            [
                (provider, f"wireguard-node-{i}"),
                ("aws", f"wireguard-gateway-{i}"),
                (provider, f"join-node-{i}"),
                (provider, f"finalize-node-{i}"),
            ]
        )
    actions.append((provider, "delete_cluster"))
    actions.extend(("aws", f"cleanup-node-{i}") for i in range(count))
    if teardown:
        actions = actions[-(count + 1) :]
    return [
        {
            "step_id": str(i),
            "provider": provider,
            "operation_kind": action,
            "target": name,
        }
        for i, (provider, action) in enumerate(actions, 1)
    ]


def setup(value):
    """Install pinned prerequisites on a SkyPilot Ubuntu GPU image, without secrets."""
    q = shlex.quote
    url = (
        "https://hybrid-assets.eks.amazonaws.com/releases/"
        + value["nodeadm_version"]
        + "/bin/linux/amd64/nodeadm"
    )
    return "\n".join(
        [
            "set -eu",
            'test "$(uname -m)" = x86_64',
            "nvidia-smi >/dev/null",
            "curl --fail --silent --show-error --proto '=https' --tlsv1.2 https://nvidia.github.io/libnvidia-container/gpgkey -o /tmp/adp-nvidia-key.asc",
            "printf '%s  %s\\n' c880576d6cf75a48e5027a871bac70fd0421ab07d2b55f30877b21f1c87959c9 /tmp/adp-nvidia-key.asc | sha256sum -c -",
            "sudo gpg --batch --yes --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg /tmp/adp-nvidia-key.asc",
            "rm /tmp/adp-nvidia-key.asc",
            "printf '%s\\n' 'deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://nvidia.github.io/libnvidia-container/stable/deb/amd64 /' | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null",
            "sudo apt-get update -qq",
            "sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "
            + q("wireguard-tools=" + value["wireguard_version"])
            + " "
            + " ".join(
                q(name + "=" + value["nvidia_toolkit_version"])
                for name in (
                    "nvidia-container-toolkit",
                    "nvidia-container-toolkit-base",
                    "libnvidia-container1",
                    "libnvidia-container-tools",
                )
            ),
            "curl --fail --silent --show-error --proto '=https' --tlsv1.2 "
            + q(url)
            + " -o /tmp/adp-nodeadm",
            "printf '%s  %s\\n' "
            + q(value["nodeadm_sha256"])
            + " /tmp/adp-nodeadm | sha256sum -c -",
            "sudo install -o root -g root -m 0755 /tmp/adp-nodeadm /usr/local/bin/nodeadm",
            "rm /tmp/adp-nodeadm",
            'for unit in docker containerd; do if systemctl is-active --quiet "$unit"; then sudo systemctl stop "$unit"; fi; done',
            "sudo /usr/local/bin/nodeadm install "
            + q(value["kubernetes_version"])
            + " --credential-provider ssm",
            "nvidia-ctk --version >/dev/null",
            "wg --version >/dev/null",
        ]
    )
