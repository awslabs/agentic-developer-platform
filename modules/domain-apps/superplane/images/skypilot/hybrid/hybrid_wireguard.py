#!/usr/bin/env python3
"""Port the existing AISuperPlane WireGuard/DNAT steps, without gateway creation.

Run as root on the exact owned GPU node or explicitly selected existing gateway.
Input is JSON on stdin. The original agent verifies AWS instance/ENI/IP ownership
before invoking it and retains the returned public peer identity for cleanup.
"""

import base64
import fcntl
import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

STATE = Path("/var/lib/adp-superplane-wireguard")


class Refusal(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Refusal(message)


def run(args, *, data=None, allowed=(0,)):
    result = subprocess.run(
        args, input=data, text=True, capture_output=True, timeout=30
    )
    require(
        result.returncode in allowed, "WireGuard command failed; inspect the exact host"
    )
    return result.stdout.strip(), result.returncode


def public_key(value):
    require(
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9+/]{43}=", value)
        and len(base64.b64decode(value, validate=True)) == 32,
        "Invalid WireGuard public key",
    )
    return value


def ipv4(value):
    address = ipaddress.IPv4Address(value)
    require(
        not (address.is_multicast or address.is_loopback or address.is_unspecified),
        "A unicast IPv4 address is required",
    )
    return str(address)


def save(path, value):
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w") as stream:
        stream.write(json.dumps(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def route_conflicts(routes, allowed):
    """Do not repeat the old broad route that broke Nebius intra-VPC traffic."""
    for route in routes:
        if route.get("dev") in {"wg0", "dummy0"} or route.get("dst") in {
            None,
            "default",
        }:
            continue
        local = ipaddress.ip_network(route["dst"], strict=False)
        require(
            not any(local.overlaps(network) for network in allowed),
            "WireGuard route overlaps an existing provider-local route",
        )


def provider_private_ips(value):
    addresses = value.get("provider_private_ips", [])
    require(
        isinstance(addresses, list)
        and len(addresses) <= 64
        and all(isinstance(a, str) for a in addresses)
        and addresses == sorted(set(addresses)),
        "Invalid owned provider peer addresses",
    )
    if not addresses:
        return []
    forbidden = {
        value[k]
        for k in (
            "gateway_vpc_ip",
            "node_tunnel_ip",
            "gateway_tunnel_ip",
            "gateway_endpoint",
        )
    }
    for address in addresses:
        require(
            ipv4(address) == address
            and ipaddress.IPv4Address(address).is_private
            and address not in forbidden,
            "Provider peer collides with the selected hybrid network",
        )
    return addresses


def provider_route_code(route, action):
    """A persistent hook may add/delete its exact route, never replace one."""
    return "\n".join(
        [
            "import json,subprocess",
            "r=" + repr(route),
            "rows=json.loads(subprocess.check_output(['ip','-j','route','show','exact',r['destination']]))",
            "if len(rows)>1 or any(v.get('dev')!=r['dev'] or v.get('gateway')!=r.get('gateway') for v in rows): raise RuntimeError('Owned provider peer route changed')",
            "args=['ip','route'," + repr(action) + ",r['destination']]",
            "if r.get('gateway'): args+=['via',r['gateway']]",
            "args+=['dev',r['dev']]",
            "if "
            + ("not rows" if action == "add" else "rows")
            + ": subprocess.run(args,check=True)",
        ]
    )


def provider_route_hooks(value, marker):
    """Preserve observed owned peers through the physical path before wg0."""
    addresses = provider_private_ips(value)
    if not addresses:
        return ""
    saved_path = marker.with_suffix(".provider-routes.json")
    if saved_path.exists():
        require(
            not saved_path.is_symlink()
            and saved_path.stat().st_uid == 0
            and saved_path.stat().st_mode & 0o077 == 0,
            "Provider route marker must remain private",
        )
        saved = json.loads(saved_path.read_text())
        require(
            saved["provider_private_ips"] == addresses, "Owned provider roster changed"
        )
        routes = saved["routes"]
    else:
        interfaces = json.loads(run(["ip", "-j", "-4", "address", "show"])[0])
        own = {
            a["local"]
            for i in interfaces
            for a in i.get("addr_info", [])
            if a.get("family") == "inet"
        }
        allowed = [ipaddress.IPv4Network(c) for c in value["allowed_cidrs"]]
        routes = []
        for address in addresses:
            if address in own or not any(
                ipaddress.IPv4Address(address) in c for c in allowed
            ):
                continue
            current = json.loads(run(["ip", "-j", "route", "get", address])[0])
            require(
                len(current) == 1
                and current[0].get("dev") not in {None, "wg0", "dummy0", "lo"}
                and current[0].get("type", "unicast") == "unicast",
                "Original provider peer physical route unavailable",
            )
            path = current[0]
            require(
                re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", path["dev"]),
                "Invalid provider interface",
            )
            route = {
                "destination": address + "/32",
                "dev": path["dev"],
                "gateway": ipv4(path["gateway"]) if path.get("gateway") else None,
            }
            exact = json.loads(
                run(["ip", "-j", "route", "show", "exact", route["destination"]])[0]
            )
            require(
                len(exact) <= 1
                and all(
                    v.get("dev") == route["dev"]
                    and v.get("gateway") == route["gateway"]
                    for v in exact
                ),
                "Existing provider peer route differs",
            )
            route["owned"] = not exact
            routes.append(route)
        save(saved_path, {"provider_private_ips": addresses, "routes": routes})
    hooks = []
    for route in routes:
        if not route["owned"]:
            continue
        # Apply before wg-quick and use the identical guarded command on reboot.
        run(["python3", "-c", provider_route_code(route, "add")])
        for hook, action in (("PreUp", "add"), ("PostDown", "del")):
            command = "python3 -c " + shlex.quote(
                "exec(" + repr(provider_route_code(route, action)) + ")"
            )
            hooks.append(hook + " = " + command + "\n")
    return "".join(hooks)


def verify_provider_routes(value):
    for address in provider_private_ips(value):
        rows = json.loads(run(["ip", "-j", "route", "get", address])[0])
        require(
            len(rows) == 1 and rows[0].get("dev") not in {None, "wg0", "dummy0"},
            "Owned provider peer route was diverted into WireGuard",
        )


def private_dns_hooks(value):
    if not value.get("private_api_dns"):
        return ""
    run(["systemctl", "is-active", "systemd-resolved"])
    return (
        "PostUp = ip link show dummy0 >/dev/null 2>&1 || ip link add dummy0 type dummy\n"
        "PostUp = ip address replace " + value["gateway_vpc_ip"] + "/32 dev dummy0\n"
        "PostUp = ip link set dummy0 up\n"
        "PostUp = resolvectl dns %i " + value["gateway_tunnel_ip"] + "\n"
        "PostUp = resolvectl domain %i ~eks.amazonaws.com\n"
        "PostUp = resolvectl default-route %i no\n"
        "PostDown = resolvectl revert %i 2>/dev/null || true\n"
    )


def node(value, marker):
    gateway_key = public_key(value["gateway_public_key"])
    allowed = [ipaddress.IPv4Network(cidr) for cidr in value["allowed_cidrs"]]
    require(
        allowed and all(network.prefixlen >= 8 for network in allowed),
        "Explicit bounded WireGuard routes are required",
    )
    require(
        any(
            ipaddress.IPv4Address(value["gateway_tunnel_ip"]) in network
            for network in allowed
        ),
        "Gateway tunnel route is missing",
    )
    require(
        any(
            ipaddress.IPv4Network(value["gateway_vpc_cidr"]).subnet_of(network)
            for network in allowed
        ),
        "The selected EKS VPC route is missing",
    )
    routes = json.loads(run(["ip", "-j", "route", "show", "scope", "link"])[0])
    route_conflicts(routes, allowed)
    configuration = Path("/etc/wireguard/wg0.conf")
    key_path = Path("/etc/wireguard/adp-superplane.key")
    configuration.parent.mkdir(mode=0o700, exist_ok=True)
    require(
        configuration.parent.stat().st_uid == 0
        and configuration.parent.stat().st_mode & 0o022 == 0,
        "WireGuard configuration directory ownership differs",
    )
    require(
        marker.exists() or not configuration.exists(),
        "Refusing to replace an unowned WireGuard configuration",
    )
    if not marker.exists():
        for interface in ("wg0", "dummy0"):
            require(
                run(["ip", "link", "show", interface], allowed=(0, 1))[1] == 1,
                "Refusing to adopt an existing node tunnel or dummy interface",
            )
    if not marker.exists():
        save(marker, value)
    else:
        require(
            json.loads(marker.read_text()) == value,
            "Original WireGuard node binding changed",
        )
    if not key_path.exists():
        private = run(["wg", "genkey"])[0]
        descriptor = os.open(
            key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "w") as stream:
            stream.write(private + "\n")
    require(
        key_path.stat().st_uid == 0 and key_path.stat().st_mode & 0o077 == 0,
        "WireGuard private key must remain private",
    )
    private = key_path.read_text().strip()
    peer = public_key(run(["wg", "pubkey"], data=private + "\n")[0])
    dns_hooks = provider_route_hooks(value, marker) + private_dns_hooks(value)
    text = (
        "[Interface]\nAddress = "
        + value["node_tunnel_ip"]
        + "/32\nPrivateKey = "
        + private
        + "\n"
        + dns_hooks
        + "\n[Peer]\nPublicKey = "
        + gateway_key
        + "\nEndpoint = "
        + value["gateway_endpoint"]
        + ":"
        + str(value["port"])
        + "\nAllowedIPs = "
        + ", ".join(map(str, allowed))
        + "\nPersistentKeepalive = 25\n"
    )
    if configuration.exists():
        require(
            configuration.read_text() == text, "Owned WireGuard configuration changed"
        )
    else:
        descriptor = os.open(
            configuration, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "w") as stream:
            stream.write(text)
    del private, text
    _, exists = run(["ip", "link", "show", "wg0"], allowed=(0, 1))
    if exists:
        run(["wg-quick", "up", "wg0"])
    require(
        run(["wg", "show", "wg0", "public-key"])[0] == peer,
        "The running node WireGuard key differs from this operation",
    )
    run(["systemctl", "enable", "wg-quick@wg0"])
    if value.get("private_api_dns"):
        # Reconcile an already-running original interface as well as reboot hooks.
        run(["resolvectl", "dns", "wg0", value["gateway_tunnel_ip"]])
        run(["resolvectl", "domain", "wg0", "~eks.amazonaws.com"])
        run(["resolvectl", "default-route", "wg0", "no"])
    _, exists = run(["ip", "link", "show", "dummy0"], allowed=(0, 1))
    if exists:
        run(["ip", "link", "add", "dummy0", "type", "dummy"])
    run(["ip", "address", "replace", value["gateway_vpc_ip"] + "/32", "dev", "dummy0"])
    run(["ip", "link", "set", "dummy0", "up"])
    verify_provider_routes(value)
    return {"status": "node-configured", "node_public_key": peer, "verified": False}


def peer_inventory():
    output = run(["wg", "show", "wg0", "allowed-ips"])[0]
    return {
        line.split()[0]: line.split(maxsplit=1)[1].replace(",", " ").split()
        for line in output.splitlines()
        if line.strip()
    }


def peer_conflicts(peers, key, address):
    target = ipaddress.IPv4Address(address)
    for peer, routes in peers.items():
        if peer == key:
            continue
        for route in routes:
            if route == "(none)":
                continue
            network = ipaddress.ip_network(route)
            if network.version == 4 and target in network:
                return True
    return False


def conflicting_dnat(output, address, owned_rules):
    """Only exact journaled rules may already target this node's VPC alias."""
    seen = set()
    for line in output.splitlines():
        args = shlex.split(line)
        if "-j" not in args or args[args.index("-j") + 1] != "DNAT":
            continue
        destination = ipaddress.IPv4Network(
            args[args.index("-d") + 1] if "-d" in args else "0.0.0.0/0",
            strict=False,
        )
        matches = ipaddress.IPv4Address(address) in destination
        if "-d" in args and args[args.index("-d") - 1] == "!":
            matches = not matches
        if not matches:
            continue
        if "!" in args or destination != ipaddress.IPv4Network(address + "/32"):
            return True
        # iptables -S adds /32 and the protocol match module. Normalize only
        # these two spellings; extra selectors, ports or targets are foreign.
        if args[:2] != ["-A", "PREROUTING"] or "-p" not in args:
            return True
        if "-m" in args:
            index = args.index("-m")
            if args[index + 1] != args[args.index("-p") + 1]:
                return True
            del args[index : index + 2]
        args[args.index("-d") + 1] = address
        normalized = tuple(args[1:])
        if args[1:] not in owned_rules or normalized in seen:
            return True
        seen.add(normalized)
    return False


def gateway_rules(value):
    """Forward kubelet HTTPS and Cilium VXLAN only to this original node."""
    rules = []
    for protocol, port in (("tcp", "10250"), ("udp", "8472")):
        rules.extend(
            [
                [
                    "PREROUTING",
                    "-d",
                    value["gateway_vpc_ip"],
                    "-p",
                    protocol,
                    "--dport",
                    port,
                    "-j",
                    "DNAT",
                    "--to-destination",
                    value["node_tunnel_ip"] + ":" + port,
                ],
                [
                    "POSTROUTING",
                    "-d",
                    value["node_tunnel_ip"],
                    "-p",
                    protocol,
                    "--dport",
                    port,
                    "-j",
                    "MASQUERADE",
                ],
            ]
        )
    return rules


def pod_route(value, marker, saved, peers):
    """Extend only this operation's existing peer with its verified Pod slice."""
    require(saved is not None, "Pod routing requires the original installed peer")
    cidr = str(ipaddress.IPv4Network(value["pod_cidr"]))
    pool = ipaddress.IPv4Network(value["remote_pod_cidr"])
    network = ipaddress.IPv4Network(cidr)
    require(
        network.subnet_of(pool) and 16 <= network.prefixlen <= 28,
        "Pod range is outside installed remote networks",
    )
    require(
        not network.overlaps(ipaddress.IPv4Network(value["gateway_vpc_cidr"])),
        "Pod range overlaps the VPC",
    )
    key = value["node_public_key"]
    tunnel = value["node_tunnel_ip"] + "/32"
    require(saved.get("pod_cidr") in (None, cidr), "Original peer Pod range changed")
    require(
        saved.get("remote_pod_cidr") in (None, str(pool)),
        "Original peer Pod pool changed",
    )
    for peer, ranges in peers.items():
        if peer != key:
            require(
                all(
                    r == "(none)" or not network.overlaps(ipaddress.ip_network(r))
                    for r in ranges
                ),
                "Another peer owns an overlapping Pod range",
            )
    routes = json.loads(run(["ip", "-j", "route", "show", "exact", cidr])[0])
    require(
        not routes
        or (
            saved.get("pod_cidr") == cidr
            and len(routes) == 1
            and routes[0].get("dev") == "wg0"
            and not routes[0].get("gateway")
        ),
        "Refusing to adopt or replace an existing Pod route",
    )
    if "pod_cidr" not in saved:
        saved["pod_cidr"] = cidr
        saved["remote_pod_cidr"] = str(pool)
        save(marker, saved)
    run(["wg", "set", "wg0", "peer", key, "allowed-ips", tunnel + "," + cidr])
    if not routes:
        run(["ip", "route", "add", cidr, "dev", "wg0"])
    return {"status": "gateway-pod-route-configured", "pod_cidr": cidr}


def gateway(value, marker):
    key = public_key(value["node_public_key"])
    require(
        Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() == "1",
        "Enable forwarding on the existing gateway before use",
    )
    interfaces = [
        path.parent.name
        for path in Path("/sys/class/net").glob("*/address")
        if path.read_text().strip().lower() == value["gateway_eni_mac"].lower()
    ]
    require(len(interfaces) == 1, "The approved gateway ENI MAC is not present")
    device = interfaces[0]
    routes = json.loads(run(["ip", "-j", "route", "get", value["node_tunnel_ip"]])[0])
    require(
        routes and routes[0].get("dev") == "wg0",
        "Node tunnel IP must use the existing gateway WireGuard route",
    )
    peers = peer_inventory()
    tunnel = value["node_tunnel_ip"] + "/32"
    require(
        not peer_conflicts(peers, key, value["node_tunnel_ip"]),
        "Another gateway peer owns this node tunnel IP",
    )
    rules = gateway_rules(value)
    original = {
        k: v
        for k, v in value.items()
        if k not in {"action", "pod_cidr", "remote_pod_cidr"}
    }
    saved = json.loads(marker.read_text()) if marker.exists() else None
    expected = [tunnel] + (
        [saved["pod_cidr"]] if saved and saved.get("pod_cidr") else []
    )
    require(
        key not in peers or set(peers[key]) in (set([tunnel]), set(expected)),
        "Gateway peer address differs",
    )
    owned_rules = []
    if saved is not None:
        require(saved["binding"] == original, "Original gateway peer binding changed")
        require(
            value["action"] == "remove" or saved.get("desired") != "absent",
            "Original gateway peer was removed",
        )
        # Older markers own only kubelet rules. A retry may add VXLAN only after
        # proving its rules absent, then journaling them before the first write.
        owned_rules = saved.get("rules", rules[:2])
        require(owned_rules in (rules[:2], rules), "Original gateway rules changed")
    if value["action"] == "route":
        require(key in peers, "Original gateway peer is absent")
        return pod_route(value, marker, saved, peers)
    require(
        not conflicting_dnat(
            run(["iptables", "-t", "nat", "-S", "PREROUTING"])[0],
            value["gateway_vpc_ip"],
            owned_rules,
        ),
        "This gateway VPC IP is already mapped to another node",
    )
    present_rules = [
        run(["iptables", "-t", "nat", "-C", *rule], allowed=(0, 1))[1] == 0
        for rule in rules
    ]
    addresses = json.loads(run(["ip", "-j", "address", "show", "dev", device])[0])
    ip_present = any(
        item.get("local") == value["gateway_vpc_ip"]
        for interface in addresses
        for item in interface.get("addr_info", [])
    )
    if saved is None:
        require(
            value["action"] == "add" and key not in peers and not any(present_rules),
            "Refusing to adopt an existing gateway peer/rule",
        )
        saved = {"binding": original, "ip_was_present": ip_present, "rules": rules}
        save(marker, saved)
        owned_rules = rules
    elif value["action"] == "add" and owned_rules != rules:
        require(not any(present_rules[2:]), "Refusing to adopt existing VXLAN rules")
        saved["rules"] = rules
        save(marker, saved)
        owned_rules = rules
    if value["action"] == "remove":
        # Persist removal intent first so boot replay cannot resurrect a peer
        # when the process stops partway through cleanup.
        saved["desired"] = "absent"
        save(marker, saved)
        if saved.get("pod_cidr"):
            cidr = saved["pod_cidr"]
            routes = json.loads(run(["ip", "-j", "route", "show", "exact", cidr])[0])
            require(
                not routes
                or (
                    len(routes) == 1
                    and routes[0].get("dev") == "wg0"
                    and not routes[0].get("gateway")
                ),
                "Owned Pod route was replaced",
            )
            if routes:
                run(["ip", "route", "del", cidr, "dev", "wg0"])
        if key in peers:
            run(["wg", "set", "wg0", "peer", key, "remove"])
        for rule, present in zip(rules, present_rules):
            if present and rule in owned_rules:
                run(["iptables", "-t", "nat", "-D", *rule])
        if not saved["ip_was_present"] and ip_present:
            run(
                ["ip", "address", "del", value["gateway_vpc_ip"] + "/32", "dev", device]
            )
        return {"status": "gateway-peer-removed", "shared_gateway_preserved": True}
    if not ip_present:
        run(["ip", "address", "add", value["gateway_vpc_ip"] + "/32", "dev", device])
    run(["wg", "set", "wg0", "peer", key, "allowed-ips", ",".join(expected)])
    for rule, present in zip(rules, present_rules):
        if not present:
            run(["iptables", "-t", "nat", "-A", *rule])
    return {"status": "gateway-peer-configured", "verified": False}


def restore_gateway():
    """Boot-only replay of root-owned markers, using the same guarded commands."""
    for marker in sorted(STATE.glob("*.json")):
        require(
            not marker.is_symlink()
            and marker.stat().st_uid == 0
            and marker.stat().st_mode & 0o077 == 0,
            "Gateway marker must remain private",
        )
        saved = json.loads(marker.read_text())
        value = saved.get("binding")
        require(
            isinstance(value, dict) and value.get("role") == "gateway",
            "Unknown gateway marker",
        )
        if saved.get("desired") == "absent":
            # A cold boot already cleared transient peer/routes/NAT. A newer
            # allocation can reuse this slot; old removal markers must not act
            # against its restored peer or route.
            continue
        gateway({**value, "action": "add"}, marker)
        if saved.get("pod_cidr"):
            gateway(
                {
                    **value,
                    "action": "route",
                    "pod_cidr": saved["pod_cidr"],
                    "remote_pod_cidr": saved["remote_pod_cidr"],
                },
                marker,
            )


def verify(value):
    if value["role"] == "node":
        verify_provider_routes(value)
    key = public_key(
        value["node_public_key"]
        if value["role"] == "gateway"
        else value["gateway_public_key"]
    )
    rows = dict(
        line.split()
        for line in run(["wg", "show", "wg0", "latest-handshakes"])[0].splitlines()
        if line.strip()
    )
    require(
        key in rows and 0 <= time.time() - int(rows[key]) <= 180,
        "No recent handshake with the exact peer",
    )
    target = (
        value["node_tunnel_ip"]
        if value["role"] == "gateway"
        else value["gateway_tunnel_ip"]
    )
    routes = json.loads(run(["ip", "-j", "route", "get", target])[0])
    require(
        routes and routes[0].get("dev") == "wg0",
        "Exact peer route does not use WireGuard",
    )
    if value["role"] == "gateway":
        with socket.create_connection((value["node_tunnel_ip"], 10250), timeout=5):
            pass
    return {"status": "tunnel-verified", "kubernetes_logs_verified": False}


def main():
    try:
        require(os.geteuid() == 0, "Run on the selected host as root")
        if sys.argv[1:] == ["--restore-gateway"]:
            STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
            require(
                STATE.stat().st_uid == 0 and STATE.stat().st_mode & 0o077 == 0,
                "WireGuard state directory must remain private",
            )
            descriptor = os.open(
                STATE / "host.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(descriptor, "w") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                restore_gateway()
            return 0
        require(not sys.argv[1:], "Unknown WireGuard command")
        raw = sys.stdin.buffer.read(32769)
        require(0 < len(raw) <= 32768, "Invalid WireGuard input size")
        value = json.loads(raw)
        common = {
            "operation_id",
            "role",
            "action",
            "gateway_vpc_ip",
            "gateway_vpc_cidr",
            "node_tunnel_ip",
        }
        fields = (
            {
                "gateway_public_key",
                "gateway_tunnel_ip",
                "gateway_endpoint",
                "port",
                "allowed_cidrs",
            }
            if value.get("role") == "node"
            else {"node_public_key", "gateway_eni_mac"}
        )
        if value.get("role") == "gateway" and value.get("action") == "route":
            fields |= {"pod_cidr", "remote_pod_cidr"}
        require(
            set(value)
            - (
                {"private_api_dns", "provider_private_ips"}
                if value.get("role") == "node"
                else set()
            )
            == common | fields,
            "WireGuard input must contain only the documented public peer fields",
        )
        require(
            str(uuid.UUID(value["operation_id"])) == value["operation_id"],
            "Original operation UUID required",
        )
        require(
            value["role"] in {"node", "gateway"}
            and value["action"] in {"add", "remove", "verify", "route"},
            "Invalid WireGuard action",
        )
        for name in ("gateway_vpc_ip", "node_tunnel_ip"):
            value[name] = ipv4(value[name])
        require(
            ipaddress.IPv4Address(value["gateway_vpc_ip"])
            in ipaddress.IPv4Network(value["gateway_vpc_cidr"]),
            "Gateway IP is outside the approved VPC",
        )
        if value["role"] == "node":
            require(
                "private_api_dns" not in value
                or type(value["private_api_dns"]) is bool,
                "Invalid private API DNS option",
            )
            require(
                value["action"] not in {"remove", "route"},
                "Owned node teardown follows provider removal",
            )
            value["gateway_endpoint"] = ipv4(value["gateway_endpoint"])
            value["gateway_tunnel_ip"] = ipv4(value["gateway_tunnel_ip"])
            require(
                type(value["port"]) is int and 1 <= value["port"] <= 65535,
                "Invalid WireGuard port",
            )
        else:
            require(
                re.fullmatch(
                    r"(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}", value["gateway_eni_mac"]
                ),
                "Exact gateway ENI MAC required",
            )
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(
            STATE.stat().st_uid == 0 and STATE.stat().st_mode & 0o077 == 0,
            "WireGuard state directory must remain private",
        )
        # One original allocation can contain several nodes on the same gateway.
        marker = STATE / (
            value["operation_id"] + "-" + value["node_tunnel_ip"] + ".json"
        )
        descriptor = os.open(
            STATE / "host.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = (
                verify(value)
                if value["action"] == "verify"
                else (
                    node(value, marker)
                    if value["role"] == "node"
                    else gateway(value, marker)
                )
            )
        print(json.dumps(result))
        return 0
    except Refusal as exc:
        print(json.dumps({"status": "incomplete", "message": str(exc)}))
        return 2
    except Exception:
        print(
            json.dumps(
                {
                    "status": "incomplete",
                    "message": "WireGuard step failed; inspect this exact peer and its private state",
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
