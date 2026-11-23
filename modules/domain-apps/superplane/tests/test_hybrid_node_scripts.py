import hashlib
import importlib.util
import ipaddress
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest


SCRIPTS = Path(__file__).parents[1] / "agent/skills/skypilot/scripts"


def module(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


node = module("hybrid_node")
network = module("hybrid_wireguard")


def input_value():
    return {
        "action": "join",
        "operation_id": "11111111-1111-4111-8111-111111111111",
        "gateway_node_ip": "10.192.0.20",
        "gateway_vpc_cidr": "10.192.0.0/16",
        "eks_remote_node_cidrs": ["10.200.0.0/16"],
        "network_mode": "wireguard-dnat",
        "nodeadm_validation_skips": ["node-ip-validation", "cni-validation"],
    }


@pytest.mark.parametrize("old", ["", " --node-ip=10.0.0.11", " --node-ip 10.0.0.11"])
def test_real_environment_file_preserves_nodeadm_flags_and_closing_quote(old):
    source = (
        'OTHER="unchanged"\nNODEADM_KUBELET_ARGS="--config=/etc/eks/kubelet/config.json '
        "--node-labels=eks.amazonaws.com/compute-type=hybrid" + old + '"\n'
    )
    rewritten = node.nodeadm_environment(source, "10.192.0.20")
    result = subprocess.run(
        [
            "bash",
            "-c",
            rewritten + '\nprintf "%s\\n%s" "$OTHER" "$NODEADM_KUBELET_ARGS"',
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == (
        "unchanged\n--config=/etc/eks/kubelet/config.json "
        "--node-labels=eks.amazonaws.com/compute-type=hybrid --node-ip=10.192.0.20"
    )
    assert node.nodeadm_environment(rewritten, "10.192.0.20") == rewritten


def test_legacy_dnat_validation_exception_is_explicit():
    value = input_value()
    assert node.validate(value) == value
    value["nodeadm_validation_skips"] = []
    with pytest.raises(node.Refusal, match="outside the remote-node CIDRs"):
        node.validate(value)
    value["nodeadm_validation_skips"] = ["anything-else"]
    with pytest.raises(node.Refusal, match="Unsupported"):
        node.validate(value)


def test_node_ip_must_be_in_actual_selected_gateway_vpc():
    value = input_value()
    value["gateway_node_ip"] = "10.193.0.20"
    with pytest.raises(node.Refusal, match="outside the gateway VPC"):
        node.validate(value)


def test_nccl_provider_local_route_is_not_stolen_by_wireguard():
    routes = [
        {"dst": "10.0.0.0/24", "dev": "eth0"},
        {"dst": "10.100.0.0/24", "dev": "wg0"},
    ]
    network.route_conflicts(routes, [ipaddress.IPv4Network("10.192.0.0/16")])
    with pytest.raises(network.Refusal, match="provider-local"):
        network.route_conflicts(routes, [ipaddress.IPv4Network("10.0.0.0/8")])


def test_gateway_refuses_shared_node_ip_even_with_broad_or_comma_routes(monkeypatch):
    monkeypatch.setattr(
        network, "run", lambda args: ("other\t10.100.0.0/24,10.101.0.2/32\n", 0)
    )
    peers = network.peer_inventory()
    assert network.peer_conflicts(peers, "new", "10.100.0.3")
    assert network.peer_conflicts(peers, "new", "10.101.0.2")
    assert not network.peer_conflicts(peers, "new", "10.102.0.2")


def test_gateway_detects_existing_dnat_for_another_node():
    rules = "-A PREROUTING -d 10.192.0.20/32 -p tcp -m tcp --dport 10250 -j DNAT --to-destination 10.100.0.2:10250"
    assert network.conflicting_dnat(rules, "10.192.0.20", "10.100.0.3:10250")
    assert network.conflicting_dnat(
        rules, "10.192.0.20", ""
    )  # first installation cannot adopt it
    assert not network.conflicting_dnat(rules, "10.192.0.20", "10.100.0.2:10250")
    assert not network.conflicting_dnat(rules, "10.192.0.21", "10.100.0.3:10250")


def test_activation_reaches_nodeadm_only_through_private_inherited_fd(
    tmp_path, monkeypatch, capfd
):
    registration = tmp_path / "registration"
    binary = tmp_path / "nodeadm"
    secret = "fixture-activation-must-not-be-output"
    binary.write_text(
        """#!/usr/bin/env python3
import json,sys
from pathlib import Path
config=json.loads(Path(sys.argv[3].removeprefix('file://')).read_text())
assert config['spec']['hybrid']['ssm']['activationCode']=="""
        + repr(secret)
        + """
assert sys.argv[4:]==['--skip','node-ip-validation','--skip','cni-validation']
print(config['spec']['hybrid']['ssm']['activationCode'])
print(config['spec']['hybrid']['ssm']['activationCode'],file=sys.stderr)
Path("""
        + repr(str(registration))
        + """).write_text(json.dumps({'ManagedInstanceID':'mi-0123456789abcdef0','Region':'us-east-1'}))
"""
    )
    binary.chmod(0o755)

    class ApprovedBinary:
        def is_file(self):
            return True

        def stat(self):
            return SimpleNamespace(st_uid=0, st_mode=0o755)

        def read_bytes(self):
            return binary.read_bytes()

        def __str__(self):
            return str(binary)

    real_path = Path
    monkeypatch.setattr(
        node,
        "Path",
        lambda value: (
            ApprovedBinary()
            if value == "/usr/local/bin/nodeadm"
            else registration
            if value == "/var/lib/amazon/ssm/registration"
            else real_path(value)
        ),
    )
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(node, "STATE", state)
    runtime_commands = []

    def runtime(args, **kwargs):
        runtime_commands.append(args)
        return "GPU-fixture" if args[0] == "nvidia-smi" else None

    monkeypatch.setattr(node, "run", runtime)
    value = input_value() | {
        "cluster_name": "fixture-cluster",
        "region": "us-east-1",
        "activation_id": "22222222-2222-4222-8222-222222222222",
        "activation_code": secret,
        "nodeadm_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "expected_gpus": 1,
    }
    assert node.join(value)["managed_node_id"] == "mi-0123456789abcdef0"
    captured = capfd.readouterr()
    assert secret not in captured.out + captured.err
    assert secret not in next(state.glob("*.json")).read_text()
    assert [
        "nvidia-ctk",
        "runtime",
        "configure",
        "--runtime=containerd",
        "--set-as-default",
    ] in runtime_commands
    with pytest.raises(node.Refusal, match="already has an SSM identity"):
        node.join(value)
