import hashlib
import importlib.util
import ipaddress
import json
import subprocess
from pathlib import Path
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


def test_wireguard_skill_executor_and_image_bytes_match_manifest():
    root = SCRIPTS.parents[3]
    source = (SCRIPTS / "hybrid_wireguard.py").read_bytes()
    for directory in (
        root / "images/skypilot/hybrid",
        root / "executor/superplane_executor/hybrid_scripts",
    ):
        assert (directory / "hybrid_wireguard.py").read_bytes() == source
    manifest = json.loads((root / "images/skypilot/hybrid/manifest.json").read_text())
    assert manifest["hybrid_wireguard"] == hashlib.sha256(source).hexdigest()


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


def test_split_dns_is_opted_in_narrow_and_persistent(monkeypatch):
    calls = []
    monkeypatch.setattr(
        network, "run", lambda args: (calls.append(args) or "active", 0)
    )
    assert network.private_dns_hooks({}) == ""
    assert calls == []
    hooks = network.private_dns_hooks(
        {
            "private_api_dns": True,
            "gateway_tunnel_ip": "10.210.0.1",
            "gateway_vpc_ip": "10.0.1.10",
        }
    )
    assert calls == [["systemctl", "is-active", "systemd-resolved"]]
    assert hooks.splitlines() == [
        "PostUp = ip link show dummy0 >/dev/null 2>&1 || ip link add dummy0 type dummy",
        "PostUp = ip address replace 10.0.1.10/32 dev dummy0",
        "PostUp = ip link set dummy0 up",
        "PostUp = resolvectl dns %i 10.210.0.1",
        "PostUp = resolvectl domain %i ~eks.amazonaws.com",
        "PostUp = resolvectl default-route %i no",
        "PostDown = resolvectl revert %i 2>/dev/null || true",
    ]
    for line in hooks.splitlines():
        subprocess.run(["bash", "-n", "-c", line.split(" = ", 1)[1]], check=True)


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
    owned = network.gateway_rules(
        {"gateway_vpc_ip": "10.192.0.20", "node_tunnel_ip": "10.100.0.2"}
    )
    foreign = network.gateway_rules(
        {"gateway_vpc_ip": "10.192.0.20", "node_tunnel_ip": "10.100.0.3"}
    )
    assert network.conflicting_dnat(rules, "10.192.0.20", foreign)
    assert network.conflicting_dnat(
        rules, "10.192.0.20", []
    )  # first installation cannot adopt it
    assert not network.conflicting_dnat(rules, "10.192.0.20", owned)
    assert not network.conflicting_dnat(rules, "10.192.0.21", foreign)


@pytest.mark.parametrize(
    "change",
    ["target", "port", "protocol", "broad", "all", "negated", "selector", "duplicate"],
)
def test_gateway_vxlan_conflicts_are_not_adopted(change):
    value = {"gateway_vpc_ip": "10.192.0.20", "node_tunnel_ip": "10.100.0.2"}
    rule = "-A PREROUTING -d 10.192.0.20/32 -p udp -m udp --dport 8472 -j DNAT --to-destination 10.100.0.2:8472"
    assert not network.conflicting_dnat(
        rule, value["gateway_vpc_ip"], network.gateway_rules(value)
    )
    if change == "target":
        rule = rule.replace("10.100.0.2:8472", "10.100.0.3:8472")
    elif change == "port":
        rule = rule.replace("--dport 8472", "--dport 8473")
    elif change == "protocol":
        rule = rule.replace("udp", "tcp")
    elif change == "broad":
        rule = rule.replace("10.192.0.20/32", "10.192.0.0/24")
    elif change == "all":
        rule = rule.replace("-d 10.192.0.20/32 ", "")
    elif change == "negated":
        rule = rule.replace("-d 10.192.0.20/32", "! -d 10.192.0.21/32")
    elif change == "selector":
        rule += " -s 10.0.0.0/8"
    else:
        rule += "\n" + rule
    assert network.conflicting_dnat(
        rule, value["gateway_vpc_ip"], network.gateway_rules(value)
    )


@pytest.fixture
def gateway_host(monkeypatch, tmp_path):
    mac = tmp_path / "eth0/address"
    mac.parent.mkdir()
    mac.write_text("00:11:22:33:44:55")
    forward = tmp_path / "ip_forward"
    forward.write_text("1")
    monkeypatch.setattr(
        network,
        "Path",
        lambda path: forward
        if path == "/proc/sys/net/ipv4/ip_forward"
        else tmp_path
        if path == "/sys/class/net"
        else Path(path),
    )
    value = {
        "action": "add",
        "role": "gateway",
        "operation_id": "11111111-1111-4111-8111-111111111111",
        "gateway_eni_mac": "00:11:22:33:44:55",
        "gateway_vpc_ip": "10.192.0.20",
        "node_tunnel_ip": "10.100.0.2",
        "node_public_key": "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg=",
    }
    host = SimpleNamespace(
        value=value,
        marker=tmp_path / "marker.json",
        peers={},
        rules=[],
        routes={},
        writes=[],
        ip_present=True,
        fail_on=None,
    )

    def run(args, **kwargs):
        if args[:5] == ["ip", "-j", "route", "show", "exact"]:
            return json.dumps(host.routes.get(args[5], [])), 0
        if args[:4] == ["ip", "-j", "route", "get"]:
            return '[{"dev":"wg0"}]', 0
        if args[:3] == ["ip", "-j", "address"]:
            return json.dumps(
                [
                    {
                        "addr_info": [{"local": value["gateway_vpc_ip"]}]
                        if host.ip_present
                        else []
                    }
                ]
            ), 0
        if args[:4] == ["wg", "show", "wg0", "allowed-ips"]:
            return "\n".join(
                key + "\t" + address for key, address in host.peers.items()
            ), 0
        if args[:4] == ["iptables", "-t", "nat", "-S"]:
            return "\n".join(
                "-A " + " ".join(rule) for rule in host.rules if rule[0] == "PREROUTING"
            ), 0
        if args[:4] == ["iptables", "-t", "nat", "-C"]:
            return "", 0 if args[4:] in host.rules else 1
        host.writes.append(args)
        assert host.marker.exists(), "Ownership must be saved before effects"
        if (
            host.fail_on is not None
            and args[:4] == ["iptables", "-t", "nat", host.fail_on]
            and "8472" in args
        ):
            host.fail_on = None
            raise network.Refusal("injected partial failure")
        if args[:4] == ["iptables", "-t", "nat", "-A"]:
            host.rules.append(args[4:])
        elif args[:4] == ["iptables", "-t", "nat", "-D"]:
            host.rules.remove(args[4:])
        elif args[:3] == ["wg", "set", "wg0"]:
            if args[-1] == "remove":
                host.peers.pop(args[4], None)
            else:
                host.peers[args[4]] = args[-1]
        elif args[:2] == ["ip", "address"]:
            host.ip_present = args[2] == "add"
        elif args[:3] == ["ip", "route", "add"]:
            host.routes[args[3]] = [{"dev": "wg0", "dst": args[3]}]
        elif args[:3] == ["ip", "route", "del"]:
            del host.routes[args[3]]
        else:
            raise AssertionError(args)
        return "", 0

    monkeypatch.setattr(network, "run", run)
    return host


def test_gateway_pod_route_retry_and_original_cleanup(gateway_host):
    host = gateway_host
    host.value["gateway_vpc_cidr"] = "10.192.0.0/16"
    network.gateway(host.value, host.marker)
    request = {
        **host.value,
        "action": "route",
        "pod_cidr": "10.211.0.0/24",
        "remote_pod_cidr": "10.211.0.0/22",
    }
    expected = {"status": "gateway-pod-route-configured", "pod_cidr": "10.211.0.0/24"}
    assert network.gateway(request, host.marker) == expected
    assert network.gateway(request, host.marker) == expected
    assert host.peers[host.value["node_public_key"]] == "10.100.0.2/32,10.211.0.0/24"
    assert len([a for a in host.writes if a[:3] == ["ip", "route", "add"]]) == 1
    # A retry of the original initial gateway action retains the routed prefix.
    network.gateway(host.value, host.marker)
    assert "10.211.0.0/24" in host.peers[host.value["node_public_key"]]
    network.gateway({**host.value, "action": "remove"}, host.marker)
    assert host.routes == {} and host.peers == {}


def test_gateway_boot_restores_active_peer_and_skips_reused_slot_tombstone(
    gateway_host, monkeypatch
):
    host = gateway_host
    host.value["gateway_vpc_cidr"] = "10.192.0.0/16"
    network.gateway(host.value, host.marker)
    route = {
        **host.value,
        "action": "route",
        "pod_cidr": "10.211.0.0/24",
        "remote_pod_cidr": "10.211.0.0/22",
    }
    network.gateway(route, host.marker)
    saved = json.loads(host.marker.read_text())
    old = host.marker.with_name("z-old.json")
    old.write_text(
        json.dumps(
            {
                **saved,
                "desired": "absent",
                "binding": {
                    **saved["binding"],
                    "operation_id": "22222222-2222-4222-8222-222222222222",
                },
            }
        )
    )
    host.peers.clear()
    host.routes.clear()
    host.rules.clear()
    host.writes.clear()

    # Only replace filesystem ownership metadata; exercise the real guarded
    # replay and command reconciliation using the recorded active allocation.
    class RootMarker:
        def __init__(self, path):
            self.path = path

        def __lt__(self, other):
            return self.path.name < other.path.name

        def is_symlink(self):
            return False

        def stat(self):
            return SimpleNamespace(st_uid=0, st_mode=0o100600)

        def read_text(self):
            return self.path.read_text()

    monkeypatch.setattr(
        network,
        "STATE",
        SimpleNamespace(
            glob=lambda pattern: [RootMarker(old), RootMarker(host.marker)]
        ),
    )
    original_gateway = network.gateway
    calls = []

    def replay(value, marker):
        calls.append((value["action"], marker.path))
        return original_gateway(value, marker.path)

    monkeypatch.setattr(network, "gateway", replay)
    network.restore_gateway()
    assert calls == [("add", host.marker), ("route", host.marker)]
    assert host.peers[host.value["node_public_key"]] == "10.100.0.2/32,10.211.0.0/24"
    assert host.routes["10.211.0.0/24"] == [{"dev": "wg0", "dst": "10.211.0.0/24"}]
    assert host.rules


@pytest.mark.parametrize(
    "conflict", ["outside", "foreign-route", "overlapping-peer", "reassigned"]
)
def test_gateway_pod_route_refuses_foreign_authority(gateway_host, conflict):
    host = gateway_host
    host.value["gateway_vpc_cidr"] = "10.192.0.0/16"
    network.gateway(host.value, host.marker)
    request = {
        **host.value,
        "action": "route",
        "pod_cidr": "10.211.0.0/24",
        "remote_pod_cidr": "10.211.0.0/22",
    }
    if conflict == "outside":
        request["pod_cidr"] = "10.212.0.0/24"
    elif conflict == "foreign-route":
        host.routes["10.211.0.0/24"] = [{"dev": "wg0"}]
    elif conflict == "overlapping-peer":
        host.peers["another"] = "10.211.0.0/23"
    else:
        network.gateway(request, host.marker)
        request["pod_cidr"] = "10.211.1.0/24"
    before = list(host.writes)
    with pytest.raises(network.Refusal):
        network.gateway(request, host.marker)
    assert host.writes == before


def test_gateway_add_retry_and_cleanup_exact_kubelet_and_vxlan(gateway_host):
    host = gateway_host
    foreign = [
        "PREROUTING",
        "-d",
        "10.192.0.21",
        "-p",
        "udp",
        "--dport",
        "8472",
        "-j",
        "DNAT",
        "--to-destination",
        "10.100.0.3:8472",
    ]
    host.rules.append(foreign)
    host.peers["foreign-key"] = "10.100.0.3/32"
    network.gateway(host.value, host.marker)
    expected_udp = [
        [
            "PREROUTING",
            "-d",
            "10.192.0.20",
            "-p",
            "udp",
            "--dport",
            "8472",
            "-j",
            "DNAT",
            "--to-destination",
            "10.100.0.2:8472",
        ],
        [
            "POSTROUTING",
            "-d",
            "10.100.0.2",
            "-p",
            "udp",
            "--dport",
            "8472",
            "-j",
            "MASQUERADE",
        ],
    ]
    assert all(rule in host.rules for rule in expected_udp)
    assert len(host.rules) == 5
    added = [
        call for call in host.writes if call[:4] == ["iptables", "-t", "nat", "-A"]
    ]
    assert len(added) == 4
    network.gateway(host.value, host.marker)
    assert (
        len(
            [
                call
                for call in host.writes
                if call[:4] == ["iptables", "-t", "nat", "-A"]
            ]
        )
        == 4
    )
    host.value["action"] = "remove"
    network.gateway(host.value, host.marker)
    network.gateway(host.value, host.marker)
    assert host.rules == [foreign] and host.peers == {"foreign-key": "10.100.0.3/32"}
    assert host.ip_present  # Original gateway alias is retained.


@pytest.mark.parametrize("phase", ["add", "remove"])
def test_gateway_partial_effects_reconcile_only_recorded_rules(gateway_host, phase):
    host = gateway_host
    if phase == "remove":
        network.gateway(host.value, host.marker)
        host.value["action"] = "remove"
    host.fail_on = "-A" if phase == "add" else "-D"
    with pytest.raises(network.Refusal, match="partial failure"):
        network.gateway(host.value, host.marker)
    assert len(json.loads(host.marker.read_text())["rules"]) == 4
    network.gateway(host.value, host.marker)
    assert len(host.rules) == (4 if phase == "add" else 0)


@pytest.mark.parametrize(
    "legacy,foreign",
    [(False, "dnat"), (False, "snat"), (True, "dnat"), (True, "snat"), (True, None)],
)
def test_new_or_legacy_marker_never_adopts_existing_vxlan(
    gateway_host, legacy, foreign
):
    host = gateway_host
    rules = network.gateway_rules(host.value)
    if legacy:
        host.marker.write_text(
            json.dumps(
                {
                    "binding": {k: v for k, v in host.value.items() if k != "action"},
                    "ip_was_present": True,
                }
            )
        )
        host.rules.extend(rules[:2])
        host.peers[host.value["node_public_key"]] = "10.100.0.2/32"
    if foreign:
        host.rules.append(rules[2 if foreign == "dnat" else 3])
        with pytest.raises(network.Refusal):
            network.gateway(host.value, host.marker)
        assert host.writes == []
    else:
        network.gateway(host.value, host.marker)
        assert host.rules == rules
        assert json.loads(host.marker.read_text())["rules"] == rules


def test_legacy_cleanup_does_not_add_vxlan_or_remove_original_alias(gateway_host):
    host = gateway_host
    host.marker.write_text(
        json.dumps(
            {
                "binding": {k: v for k, v in host.value.items() if k != "action"},
                "ip_was_present": True,
            }
        )
    )
    host.rules.extend(network.gateway_rules(host.value)[:2])
    host.peers[host.value["node_public_key"]] = "10.100.0.2/32"
    host.value["action"] = "remove"
    network.gateway(host.value, host.marker)
    assert not host.rules and not host.peers and host.ip_present
    assert all("8472" not in command for command in host.writes)


def test_gateway_only_removes_alias_added_by_original_operation(gateway_host):
    host = gateway_host
    host.ip_present = False
    network.gateway(host.value, host.marker)
    assert host.ip_present
    host.value["action"] = "remove"
    network.gateway(host.value, host.marker)
    assert not host.ip_present


def test_gateway_changed_marker_binding_refuses_all_mutations(gateway_host):
    host = gateway_host
    network.gateway(host.value, host.marker)
    host.writes.clear()
    host.value["operation_id"] = "22222222-2222-4222-8222-222222222222"
    with pytest.raises(network.Refusal, match="binding changed"):
        network.gateway(host.value, host.marker)
    assert not host.writes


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
assert '--register-with-taints=eks.amazonaws.com/compute-type=hybrid:NoSchedule' in config['spec']['kubelet']['flags']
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
    monkeypatch.setattr(
        node, "prepare_gpu_runtime", lambda count: {"ready": True, "gpu_count": count}
    )
    value = input_value() | {
        "cluster_name": "fixture-cluster",
        "region": "us-east-1",
        "activation_id": "22222222-2222-4222-8222-222222222222",
        "activation_code": secret,
        "nodeadm_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "expected_gpus": 1,
    }
    joined = node.join(value)
    assert joined["managed_node_id"] == "mi-0123456789abcdef0"
    assert set(joined) == {"status", "managed_node_id", "workload_verified"}
    assert (
        json.loads((state / (value["operation_id"] + ".json")).read_text())[
            "gpu_runtime"
        ]["ready"]
        is True
    )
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


def test_single_gpu_without_nvswitch_does_not_install_fabric_manager(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(node, "Path", lambda _: tmp_path)
    monkeypatch.setattr(
        node, "run", lambda *a, **kw: pytest.fail("unexpected installation")
    )
    assert node.fabric_manager() is False


@pytest.mark.parametrize("installed", [True, False])
@pytest.mark.parametrize("device_files", [True, False])
def test_nvswitch_prepares_matching_package_and_service(
    monkeypatch, tmp_path, installed, device_files
):
    devices = tmp_path / "dev"
    devices.mkdir()
    driver = tmp_path / "pci-driver"
    driver.mkdir()
    if device_files:
        (devices / "nvidia-nvswitch0").touch()
    else:
        # Real p5 images expose bound PCI switches before /dev entries exist.
        pci_device = tmp_path / "0000:cf:00.0"
        pci_device.mkdir()
        (driver / pci_device.name).symlink_to(pci_device, target_is_directory=True)
    release = tmp_path / "os-release"
    release.write_text('ID=ubuntu\nVERSION_ID="22.04"\n')
    monkeypatch.setattr(
        node,
        "Path",
        lambda p: devices
        if p == "/dev"
        else driver
        if p == "/sys/bus/pci/drivers/nvidia-nvswitch"
        else release
        if p == "/etc/os-release"
        else Path(p),
    )
    monkeypatch.setattr(
        node.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0 if installed else 1,
            stdout="install ok installed 535.216.01-1" if installed else "",
        ),
    )
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[0] == "nvidia-smi":
            return "\n".join(["535.216.01"] * 8)
        if args[:2] == ["dpkg", "--print-architecture"]:
            return "amd64"
        if args[0] == "dpkg-deb":
            return (
                "nvidia-fabricmanager-535" if args[-1] == "Package" else "535.216.01-1"
            )

    monkeypatch.setattr(node, "run", run)
    assert node.fabric_manager() is True
    downloads = [a for a in calls if a[0] == "curl"]
    assert len(downloads) == (0 if installed else 1)
    if downloads:
        assert (
            downloads[0][-1]
            == "https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2204/x86_64/nvidia-fabricmanager-535_535.216.01-1_amd64.deb"
        )
        assert any(a[:2] == ["dpkg", "--install"] for a in calls)
    assert calls[-1] == ["systemctl", "restart", "nvidia-fabricmanager"]


@pytest.mark.parametrize("recovers", [True, False])
def test_cuda_readiness_retries_without_reinstall_and_reports_real_error(
    monkeypatch, recovers
):
    now, attempts, preparations = [0], [], []
    monkeypatch.setattr(node.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        node.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + 60)
    )
    monkeypatch.setattr(node, "fabric_manager", lambda: preparations.append(1) or True)

    def probe(args, **kwargs):
        attempts.append(args)
        ready = recovers and len(attempts) > 1
        return SimpleNamespace(
            returncode=0 if ready else 1,
            stdout=json.dumps(
                {"ready": True, "gpu_count": 8}
                if ready
                else {"ready": False, "reason": "cuInit: CUDA error 802"}
            ),
        )

    monkeypatch.setattr(node.subprocess, "run", probe)
    if recovers:
        assert node.prepare_gpu_runtime(8)["ready"] is True
        assert len(attempts) == 2
    else:
        with pytest.raises(node.Refusal, match="CUDA error 802"):
            node.prepare_gpu_runtime(8)
        assert len(attempts) == 2
    assert preparations == [1]


def test_healthy_dlami_cuda_does_not_modify_fabric_packages(monkeypatch):
    monkeypatch.setattr(
        node, "fabric_manager", lambda: pytest.fail("healthy runtime was changed")
    )
    monkeypatch.setattr(
        node.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps({"ready": True, "gpu_count": 8})
        ),
    )
    assert node.prepare_gpu_runtime(8) == {
        "ready": True,
        "gpu_count": 8,
        "fabric_manager": False,
    }


def test_actual_probe_process_reports_cuda_initialization_failure():
    import sys

    fake_driver = "import ctypes\nfrom types import SimpleNamespace\nctypes.CDLL = lambda _: SimpleNamespace(cuInit=lambda flags: 802)\n"
    result = subprocess.run(
        [sys.executable, "-c", fake_driver + node.CUDA_PROBE, "8"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout) == {
        "ready": False,
        "reason": "cuInit: CUDA error 802",
    }


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
def test_nodeadm_private_diagnostics_redact_both_streams(
    tmp_path, monkeypatch, capfd, outcome
):
    import os
    import sys

    monkeypatch.setattr(node, "STATE", tmp_path)
    value = input_value() | {
        "activation_code": 'private-code-"-雪',
        "activation_id": "22222222-2222-4222-8222-222222222222",
    }
    secret = value["activation_code"]
    output = "SSM registration refused\n" + secret + "\n" + json.dumps(secret)[1:-1]
    if outcome == "timeout":
        capture = node.nodeadm_capture
        monkeypatch.setattr(
            node, "nodeadm_capture", lambda *args: capture(*args, timeout=0.1)
        )
    command = [
        sys.executable,
        "-c",
        "import sys,time;print("
        + repr(output)
        + ",flush=True);print("
        + repr(value["activation_id"])
        + ",file=sys.stderr,flush=True);"
        + ("time.sleep(1);" if outcome == "timeout" else "")
        + "sys.exit("
        + ("0" if outcome == "success" else "2")
        + ")",
    ]
    fd = os.memfd_create("test-private-config")
    try:
        if outcome == "success":
            node.nodeadm_init(command, fd, value)
        else:
            with pytest.raises(node.Refusal, match="private operation diagnostic"):
                node.nodeadm_init(command, fd, value)
    finally:
        os.close(fd)
    path = tmp_path / (value["operation_id"] + ".nodeadm-init.json")
    diagnostic = json.loads(path.read_text())
    assert diagnostic["operation_id"] == value["operation_id"]
    assert (
        diagnostic["status"]
        == {
            "success": "succeeded",
            "failure": "command_failed",
            "timeout": "deadline_exceeded",
        }[outcome]
    )
    assert "SSM registration refused" in diagnostic["output"]
    assert "[REDACTED]" in diagnostic["output"]
    for private in (secret, json.dumps(secret)[1:-1], value["activation_id"]):
        assert private not in diagnostic["output"]
    assert path.stat().st_mode & 0o777 == 0o600
    assert capfd.readouterr() == ("", "")
    with pytest.raises(FileExistsError):
        node.nodeadm_init(command, 0, value)


def test_nodeadm_diagnostic_refuses_symlink_before_command(tmp_path, monkeypatch):
    monkeypatch.setattr(node, "STATE", tmp_path)
    value = input_value() | {"activation_code": "secret", "activation_id": "private-id"}
    target = tmp_path / "unrelated"
    target.write_text("unchanged")
    (tmp_path / (value["operation_id"] + ".nodeadm-init.json")).symlink_to(target)
    monkeypatch.setattr(
        node.subprocess, "Popen", lambda *a, **kw: pytest.fail("must not execute")
    )
    with pytest.raises(FileExistsError):
        node.nodeadm_init([], 0, value)
    assert target.read_text() == "unchanged"


def test_node_script_image_bytes_match_manifest():
    root = SCRIPTS.parents[3]
    source = (SCRIPTS / "hybrid_node.py").read_bytes()
    assert (root / "images/skypilot/hybrid/hybrid_node.py").read_bytes() == source
    manifest = json.loads((root / "images/skypilot/hybrid/manifest.json").read_text())
    assert manifest["hybrid_node"] == hashlib.sha256(source).hexdigest()


def test_nodeadm_large_output_has_bounded_tail_without_partial_secret(
    tmp_path, monkeypatch
):
    import os
    import sys

    monkeypatch.setattr(node, "STATE", tmp_path)
    value = input_value() | {
        "activation_code": "z" * 200,
        "activation_id": "private-id",
    }
    capture = node.nodeadm_capture
    observed = []

    def bounded(*args):
        result = capture(*args)
        observed.append((len(result[0]), result[1], args[2]))
        return result

    monkeypatch.setattr(node, "nodeadm_capture", bounded)
    # The retained buffer starts halfway through the secret: even its suffix must
    # not be persisted. Enough output also proves draining avoids a full-pipe hang.
    command = [
        sys.executable,
        "-c",
        "import sys;sys.stdout.write('a'*100000+'z'*200+'b'*65836)",
    ]
    fd = os.memfd_create("test-private-config")
    try:
        node.nodeadm_init(command, fd, value)
    finally:
        os.close(fd)
    assert observed == [(65936, 166036, 65936)]
    diagnostic = json.loads(
        (tmp_path / (value["operation_id"] + ".nodeadm-init.json")).read_text()
    )
    assert diagnostic["truncated"] is True
    assert len(diagnostic["output"].encode()) <= 65536
    assert "z" not in diagnostic["output"]
