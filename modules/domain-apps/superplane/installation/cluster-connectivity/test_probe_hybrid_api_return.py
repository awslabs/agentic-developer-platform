import importlib.util
import json
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location(
    "api_return_probe", Path(__file__).with_name("probe_hybrid_api_return.py")
)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


@pytest.fixture
def scenario(monkeypatch):
    class Context:
        def load_verify_locations(self, *, cadata):
            assert cadata == "TEST-CA"

    monkeypatch.setattr(probe.ssl, "SSLContext", lambda protocol: Context())
    value = {
        "account_id": "444455556666",
        "region": "us-east-1",
        "gateway_instance_id": "i-00000000000000001",
        "gateway_eni_id": "eni-00000000000000001",
        "gateway_mac": "00:00:00:00:00:01",
        "source_cidr": "10.100.0.4/32",
        "api_hostname": "cluster.example.com",
        "api_backend_ips": ["10.10.1.4", "10.10.2.4"],
        "api_ca_pem": "TEST-CA",
    }
    state = {
        "added": False,
        "calls": [],
        "peers": "",
        "interface": "ens5",
        "delete_failed": False,
    }

    def run(args):
        state["calls"].append(args)
        if args == ["ip", "-j", "address", "show"]:
            return json.dumps(
                [
                    {
                        "ifname": "ens5",
                        "address": value["gateway_mac"],
                        "addr_info": [],
                    },
                    {
                        "ifname": "lo",
                        "addr_info": [{"local": "10.100.0.4"}]
                        if state["added"]
                        else [],
                    },
                ]
            )
        if args == ["wg", "show", "all", "allowed-ips"]:
            return state["peers"]
        if args == ["ip", "address", "add", value["source_cidr"], "dev", "lo"]:
            state["added"] = True
            return ""
        if args == ["ip", "address", "del", value["source_cidr"], "dev", "lo"]:
            if state["delete_failed"]:
                raise RuntimeError("delete failed")
            state["added"] = False
            return ""
        if args[:4] == ["ip", "-j", "route", "get"]:
            return json.dumps([{"dev": state["interface"]}])
        raise AssertionError(args)

    return value, state, run


def test_success_cleans_exact_alias_and_does_not_claim_pod_dns(scenario):
    value, state, run = scenario
    connections = []

    def connect(source, backend, hostname, context):
        connections.append((source, backend, hostname))
        return {"tls_verified": True, "http_status": 403}

    result = probe.probe(value, run, lambda _: None, connect)
    assert len(connections) == 2 and all(
        x[0] == "10.100.0.4" and x[2] == "cluster.example.com" for x in connections
    )
    assert (
        result["pod_dns_verified"] is False
        and result["temporary_address_removed"] is True
    )
    assert state["added"] is False
    assert state["calls"][-1] == ["ip", "-j", "address", "show"]
    assert [call for call in state["calls"] if call[:2] == ["ip", "address"]] == [
        ["ip", "address", "add", "10.100.0.4/32", "dev", "lo"],
        ["ip", "address", "del", "10.100.0.4/32", "dev", "lo"],
    ]


def test_failed_tls_still_removes_alias(scenario):
    value, state, run = scenario

    def failed(*args):
        raise TimeoutError("private API unavailable")

    result = probe.probe(value, run, lambda _: None, failed)
    assert not result["all_backends_reachable"]
    assert len(result["results"]) == 2
    assert all(row["error_type"] == "TimeoutError" for row in result["results"])
    assert not state["added"]
    assert state["calls"][-1] == ["ip", "-j", "address", "show"]


@pytest.mark.parametrize("peer", ["wg0 key 10.100.0.4/32\n", "wg1 key 10.100.0.0/24\n"])
def test_refuses_any_peer_owning_source(scenario, peer):
    value, state, run = scenario
    state["peers"] = peer
    with pytest.raises(ValueError, match="WireGuard peer"):
        probe.probe(value, run, lambda _: None)
    assert not state["added"]
    assert not any(call[:2] == ["ip", "address"] for call in state["calls"])


def test_does_not_remove_existing_alias(scenario):
    value, state, run = scenario
    state["added"] = True
    with pytest.raises(ValueError, match="already exists"):
        probe.probe(value, run, lambda _: None)
    assert state["added"]
    assert not any(call[:2] == ["ip", "address"] for call in state["calls"])


def test_wrong_interface_still_cleans_alias(scenario):
    value, state, run = scenario
    state["interface"] = "wg0"
    with pytest.raises(ValueError, match="egress differs"):
        probe.probe(value, run, lambda _: None)
    assert not state["added"]


def test_cleanup_failure_has_independent_read_and_cannot_claim_success(scenario):
    value, state, run = scenario
    state["delete_failed"] = True
    with pytest.raises(ValueError, match="cleanup could not be verified"):
        probe.probe(value, run, lambda _: None, lambda *args: {})
    assert state["calls"][-1] == ["ip", "-j", "address", "show"]


def test_wrong_gateway_identity_cannot_modify_host(scenario):
    value, state, run = scenario

    def wrong(value):
        raise ValueError("wrong gateway")

    with pytest.raises(ValueError, match="wrong gateway"):
        probe.probe(value, run, wrong)
    assert state["calls"] == []


def test_refuses_shared_prefix_without_host_calls(scenario):
    value, state, run = scenario
    value["source_cidr"] = "10.100.0.0/24"
    with pytest.raises(ValueError, match="reserved"):
        probe.probe(value, run, lambda _: None)
    assert state["calls"] == []


def test_uncertain_add_is_reread_and_refused_without_deleting_unknown_owner(scenario):
    value, state, run = scenario

    def timed_out(args):
        result = run(args)
        if args[:3] == ["ip", "address", "add"]:
            raise probe.subprocess.TimeoutExpired(args, 5)
        return result

    with pytest.raises(ValueError, match="ownership is uncertain"):
        probe.probe(value, timed_out, lambda _: None)
    assert state["added"]
    assert state["calls"][-1] == ["ip", "-j", "address", "show"]
    assert not any(call[:3] == ["ip", "address", "del"] for call in state["calls"])
