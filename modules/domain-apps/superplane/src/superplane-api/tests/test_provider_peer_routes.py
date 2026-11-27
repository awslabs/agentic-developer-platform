"""Provider routes preserve peers without hiding real management destinations."""

import copy
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from harness_jobs.identity import OperationRefused

from app.services.nebius_execution import node_input, provider_private_routes


@pytest.fixture
def peers(monkeypatch):
    hybrid = {
        "allowed_cidrs": ["10.0.0.0/16", "172.20.0.0/16", "10.210.0.1/32"],
        "gateway": {
            "tunnel_ip": "10.210.0.1",
            "endpoint": "198.51.100.10",
            "vpc_cidr": "10.0.0.0/16",
            "public_key": "key",
            "port": 51820,
        },
        "nodes": [
            {"gateway_vpc_ip": "10.0.80.10", "node_tunnel_ip": "10.210.0.2"},
            {"gateway_vpc_ip": "10.0.80.11", "node_tunnel_ip": "10.210.0.3"},
        ],
        "private_api_dns": True,
    }
    provider = SimpleNamespace(
        plan=SimpleNamespace(
            hybrid=hybrid, data={"endpoint": "https://cluster.eks.example.invalid"}
        ),
        scope={"operation_id": "original"},
    )
    inventory = {
        "instances": [
            {"id": "head", "addresses": ["10.0.0.47", "198.51.100.20"]},
            {"id": "worker", "addresses": ["10.0.0.14", "198.51.100.21"]},
        ]
    }
    dns = Mock(
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.80.20", 443))]
    )
    monkeypatch.setattr("app.services.nebius_execution.socket.getaddrinfo", dns)
    return provider, inventory, dns


async def test_overlapping_allocation_peers_are_preserved_without_changing_plan(peers):
    provider, inventory, dns = peers
    original = copy.deepcopy(provider.plan.hybrid)
    provider.private_route_ips = await provider_private_routes(provider, inventory)
    assert provider.private_route_ips == ["10.0.0.14", "10.0.0.47"]
    payload = await node_input(
        provider, SimpleNamespace(operation_kind="wireguard-node-0"), 0
    )
    assert payload["provider_private_ips"] == provider.private_route_ips
    assert payload["allowed_cidrs"] == original["allowed_cidrs"]
    assert payload["private_api_dns"] is True
    assert provider.plan.hybrid == original
    dns.assert_called_once_with(
        "cluster.eks.example.invalid", 443, socket.AF_INET, socket.SOCK_STREAM
    )


async def test_nonoverlapping_existing_cloud_path_has_no_extra_dns_or_payload(peers):
    provider, inventory, dns = peers
    provider.plan.hybrid["allowed_cidrs"] = ["10.192.0.0/16", "10.210.0.1/32"]
    provider.private_route_ips = await provider_private_routes(provider, inventory)
    assert provider.private_route_ips == []
    payload = await node_input(
        provider, SimpleNamespace(operation_kind="wireguard-node-0"), 0
    )
    assert "provider_private_ips" not in payload
    dns.assert_not_called()


@pytest.mark.parametrize("target", ["eks", "gateway", "tunnel"])
async def test_actual_management_destination_collision_is_still_refused(peers, target):
    provider, inventory, dns = peers
    if target == "eks":
        dns.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.14", 443))
        ]
    elif target == "gateway":
        provider.plan.hybrid["nodes"][1]["gateway_vpc_ip"] = "10.0.0.14"
    else:
        provider.plan.hybrid["nodes"][1]["node_tunnel_ip"] = "10.0.0.14"
    with pytest.raises(OperationRefused, match="actual management destination"):
        await provider_private_routes(provider, inventory)


async def test_unavailable_dns_cannot_authorize_route_exception(peers):
    provider, inventory, dns = peers
    dns.side_effect = socket.gaierror("unavailable")
    with pytest.raises(OperationRefused, match="EKS API addresses unavailable"):
        await provider_private_routes(provider, inventory)
