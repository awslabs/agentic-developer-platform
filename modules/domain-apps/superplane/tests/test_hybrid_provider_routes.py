"""Preserve real Nebius /32-provider addressing under a colliding AWS VPC route."""

import importlib.util
import json
import shlex
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "peer_network",
    Path(__file__).parents[1] / "images/skypilot/hybrid/hybrid_wireguard.py",
)
network = importlib.util.module_from_spec(spec)
spec.loader.exec_module(network)


def value():
    return {
        "provider_private_ips": ["10.0.0.14", "10.0.0.47"],
        "gateway_vpc_ip": "10.0.10.10",
        "gateway_tunnel_ip": "10.210.0.1",
        "node_tunnel_ip": "10.210.0.2",
        "gateway_endpoint": "54.1.2.3",
        "allowed_cidrs": ["10.0.0.0/16", "172.20.0.0/16", "10.210.0.1/32"],
    }


def test_nebius_default_peer_route_is_preserved_before_tunnel_with_reboot_cleanup(
    tmp_path, monkeypatch
):
    calls = []

    def run(args):
        calls.append(args)
        if args[:5] == ["ip", "-j", "-4", "address", "show"]:
            return json.dumps(
                [
                    {
                        "addr_info": [
                            {"family": "inet", "local": "10.0.0.47", "prefixlen": 32}
                        ]
                    }
                ]
            ), 0
        if args[:4] == ["ip", "-j", "route", "get"]:
            return json.dumps(
                [
                    {
                        "dst": args[-1],
                        "gateway": "169.254.169.1",
                        "dev": "network-interfa",
                    }
                ]
            ), 0
        if args[:5] == ["ip", "-j", "route", "show", "exact"]:
            return "[]", 0
        assert args[:2] == ["python3", "-c"]
        return "", 0

    monkeypatch.setattr(network, "run", run)
    marker = tmp_path / "operation.json"
    hooks = network.provider_route_hooks(value(), marker)
    saved = json.loads(marker.with_suffix(".provider-routes.json").read_text())
    assert saved["routes"] == [
        {
            "destination": "10.0.0.14/32",
            "dev": "network-interfa",
            "gateway": "169.254.169.1",
            "owned": True,
        }
    ]
    assert len([c for c in calls if c[:4] == ["ip", "-j", "route", "get"]]) == 1
    assert calls[-1][:2] == ["python3", "-c"]  # installs before caller enables wg0
    assert [line.split(" = ")[0] for line in hooks.splitlines()] == [
        "PreUp",
        "PostDown",
    ]
    for line in hooks.splitlines():
        command = line.split(" = ", 1)[1]
        subprocess.run(["bash", "-n", "-c", command], check=True)
        assert shlex.split(command)[:2] == ["python3", "-c"]


def test_persistent_route_hooks_are_idempotent_and_refuse_replaced_foreign_route(
    monkeypatch,
):
    route = {
        "destination": "10.0.0.14/32",
        "dev": "network-interfa",
        "gateway": "169.254.169.1",
        "owned": True,
    }
    rows, calls = [], []
    monkeypatch.setattr(
        subprocess, "check_output", lambda args: json.dumps(rows).encode()
    )

    def run(args, check):
        calls.append(args)
        if args[2] == "add":
            rows.append(
                {
                    "dst": route["destination"],
                    "dev": route["dev"],
                    "gateway": route["gateway"],
                }
            )
        else:
            rows.clear()

    monkeypatch.setattr(subprocess, "run", run)
    for _ in range(2):
        exec(network.provider_route_code(route, "add"), {})
    assert len(calls) == 1 and calls[0][2] == "add"
    for _ in range(2):
        exec(network.provider_route_code(route, "del"), {})
    assert len(calls) == 2 and calls[-1][2] == "del"
    rows.append({"dst": route["destination"], "dev": "foreign0", "gateway": "10.1.1.1"})
    for action in ("add", "del"):
        with pytest.raises(RuntimeError, match="route changed"):
            exec(network.provider_route_code(route, action), {})
    assert len(calls) == 2  # neither overwritten nor removed


def test_existing_exact_physical_peer_route_is_not_owned_or_deleted(
    tmp_path, monkeypatch
):
    def run(args):
        if args[:3] == ["ip", "-j", "-4"]:
            return "[]", 0
        return json.dumps(
            [{"dst": "10.0.0.14/32", "dev": "eth0", "gateway": "169.254.169.1"}]
        ), 0

    monkeypatch.setattr(network, "run", run)
    v = value()
    v["provider_private_ips"] = ["10.0.0.14"]
    marker = tmp_path / "operation.json"
    assert network.provider_route_hooks(v, marker) == ""
    assert (
        json.loads(marker.with_suffix(".provider-routes.json").read_text())["routes"][
            0
        ]["owned"]
        is False
    )


@pytest.mark.parametrize(
    "addresses",
    [
        ["10.0.10.10"],
        ["10.210.0.1"],
        ["10.210.0.2"],
        ["54.1.2.3"],
        ["8.8.8.8"],
        ["10.0.0.14", "10.0.0.14"],
        [None],
        "10.0.0.14",
    ],
)
def test_invalid_or_hybrid_colliding_peer_addresses_are_refused(addresses):
    v = value()
    v["provider_private_ips"] = addresses
    with pytest.raises(network.Refusal):
        network.provider_private_ips(v)


def test_after_tunnel_peer_route_must_still_use_provider_network(monkeypatch):
    monkeypatch.setattr(network, "run", lambda args: (json.dumps([{"dev": "wg0"}]), 0))
    with pytest.raises(network.Refusal, match="diverted"):
        network.verify_provider_routes(value())


def test_existing_nonoverlap_input_has_no_route_side_effects(tmp_path, monkeypatch):
    monkeypatch.setattr(
        network, "run", lambda args: pytest.fail("unexpected route command")
    )
    assert network.provider_route_hooks({}, tmp_path / "operation.json") == ""
