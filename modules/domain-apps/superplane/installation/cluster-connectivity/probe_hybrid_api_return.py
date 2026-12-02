#!/usr/bin/env python3
"""Bounded gateway-only API return-path diagnostic; does not prove Pod DNS.

Run on the explicitly selected gateway only after the reserved tunnel address
has no allocation, WireGuard peer or local interface owner. The installation
operator supplies the independently observed API hostname, CA and backend IPs.
Only a temporary loopback /32 is added; routes, peers, NAT and SGs are untouched.
"""

import argparse
import fcntl
import ipaddress
import json
from pathlib import Path
import re
import signal
import socket
import ssl
import subprocess
import time
import urllib.request


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(args):
    return subprocess.run(
        args, check=True, capture_output=True, text=True, timeout=5
    ).stdout


def validate(value):
    require(
        set(value)
        == {
            "account_id",
            "region",
            "gateway_instance_id",
            "gateway_eni_id",
            "gateway_mac",
            "source_cidr",
            "api_hostname",
            "api_backend_ips",
            "api_ca_pem",
        },
        "Invalid probe input fields",
    )
    for key, pattern in {
        "account_id": r"[0-9]{12}",
        "region": r"[a-z]{2}(?:-[a-z]+)+-[0-9]+",
        "gateway_instance_id": r"i-[a-f0-9]{17}",
        "gateway_eni_id": r"eni-[a-f0-9]{17}",
        "gateway_mac": r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}",
        "api_hostname": r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?",
    }.items():
        require(
            isinstance(value[key], str) and re.fullmatch(pattern, value[key]),
            "Invalid " + key,
        )
    source = ipaddress.ip_network(value["source_cidr"], strict=True)
    require(
        source.version == 4
        and source.prefixlen == 32
        and any(
            source.subnet_of(ipaddress.ip_network(c))
            for c in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        ),
        "Select a reserved RFC1918 IPv4 /32",
    )
    backends = value["api_backend_ips"]
    require(
        isinstance(backends, list)
        and 1 <= len(backends) <= 4
        and len(set(backends)) == len(backends),
        "Select one to four distinct API backends",
    )
    for ip in backends:
        address = ipaddress.ip_address(ip)
        require(
            address.version == 4
            and any(
                address in ipaddress.ip_network(c)
                for c in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ),
            "API backends must be private IPv4 addresses",
        )
    require(
        isinstance(value["api_ca_pem"], str) and len(value["api_ca_pem"]) <= 65536,
        "Invalid CA input",
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=value["api_ca_pem"])
    return str(source.network_address), context


def identity(value):
    # IMDS identity metadata only: no role credentials are requested or read.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = "http://169.254.169.254/latest/"
    request = urllib.request.Request(
        url + "api/token",
        method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
    )
    with opener.open(request, timeout=3) as response:
        token = response.read(4096).decode()

    def get(path):
        with opener.open(
            urllib.request.Request(
                url + path, headers={"X-aws-ec2-metadata-token": token}
            ),
            timeout=3,
        ) as response:
            return response.read(65536).decode()

    document = json.loads(get("dynamic/instance-identity/document"))
    require(
        document["accountId"] == value["account_id"]
        and document["region"] == value["region"]
        and document["instanceId"] == value["gateway_instance_id"],
        "Selected gateway identity differs",
    )
    eni = get(
        "meta-data/network/interfaces/macs/" + value["gateway_mac"] + "/interface-id"
    ).strip()
    require(eni == value["gateway_eni_id"], "Selected gateway interface differs")


def has_address(interfaces, address):
    return any(
        a.get("local") == address
        for interface in interfaces
        for a in interface.get("addr_info", [])
    )


def no_peer_owner(output, address):
    for line in output.splitlines():
        fields = line.split()
        require(len(fields) >= 3, "Cannot verify WireGuard peer inventory")
        for route in " ".join(fields[2:]).replace(",", " ").split():
            if route != "(none)":
                require(
                    ipaddress.ip_address(address) not in ipaddress.ip_network(route),
                    "Reserved address still belongs to a WireGuard peer",
                )


def tls_probe(address, backend, hostname, context):
    deadline = time.monotonic() + 5

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("API probe exceeded its five-second deadline")
        return seconds

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
        raw.settimeout(remaining())
        raw.bind((address, 0))
        raw.connect((backend, 443))
        raw.settimeout(remaining())
        with context.wrap_socket(raw, server_hostname=hostname) as secured:
            secured.settimeout(remaining())
            secured.sendall(
                (
                    "GET /version HTTP/1.1\r\nHost: "
                    + hostname
                    + "\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
            )
            secured.settimeout(remaining())
            response = secured.recv(4096).split(b"\r\n", 1)[0]
            match = re.fullmatch(rb"HTTP/1\.[01] ([0-9]{3})(?: .*)?", response)
            require(
                match is not None and int(match[1]) in {200, 401, 403},
                "API returned an unexpected HTTP status",
            )
            return {
                "backend_ip": backend,
                "tls_verified": True,
                "http_status": int(match[1]),
            }


def probe(value, run=command, verify_identity=identity, connect=tls_probe):
    address, context = validate(value)
    verify_identity(value)
    interfaces = json.loads(run(["ip", "-j", "address", "show"]))
    require(
        not has_address(interfaces, address),
        "Reserved address already exists on an interface",
    )
    selected = [i for i in interfaces if i.get("address") == value["gateway_mac"]]
    require(len(selected) == 1, "Selected gateway MAC is unavailable or ambiguous")
    no_peer_owner(run(["wg", "show", "all", "allowed-ips"]), address)
    created, uncertain_add, results = False, False, []
    try:
        previous_mask = signal.pthread_sigmask(
            signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT}
        )
        try:
            try:
                run(["ip", "address", "add", value["source_cidr"], "dev", "lo"])
            except subprocess.TimeoutExpired:
                uncertain_add = True
                raise
            created = True
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        for backend in value["api_backend_ips"]:
            route = json.loads(
                run(["ip", "-j", "route", "get", backend, "from", address])
            )
            require(
                len(route) == 1 and route[0].get("dev") == selected[0]["ifname"],
                "API egress differs from the selected gateway interface",
            )
            try:
                results.append(
                    connect(address, backend, value["api_hostname"], context)
                )
            except (OSError, ValueError) as error:
                results.append(
                    {
                        "backend_ip": backend,
                        "tls_verified": False,
                        "error_type": type(error).__name__,
                    }
                )
    finally:
        if created:
            previous_mask = signal.pthread_sigmask(
                signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT}
            )
            try:
                try:
                    run(["ip", "address", "del", value["source_cidr"], "dev", "lo"])
                finally:
                    require(
                        not has_address(
                            json.loads(run(["ip", "-j", "address", "show"])), address
                        ),
                        "Temporary probe address cleanup could not be verified",
                    )
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        elif uncertain_add:
            # A timed-out command may have changed the kernel before exiting.
            # Do not claim cleanup or delete an address with uncertain ownership.
            require(
                not has_address(
                    json.loads(run(["ip", "-j", "address", "show"])), address
                ),
                "Address add timed out and the alias is present; ownership is uncertain. The installation operator must verify and remove the exact probe alias before proceeding.",
            )
    return {
        "scope": "gateway-tunnel-source-api-return-only",
        "pod_dns_verified": False,
        "temporary_address_removed": True,
        "all_backends_reachable": all(result.get("tls_verified") for result in results),
        "results": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()

    def interrupted(signum, frame):
        raise RuntimeError("Gateway diagnostic interrupted")

    # Serialize this diagnostic locally. External operators still must coordinate
    # reserved-address ownership; this lock cannot fence unrelated allocation.
    with open("/run/adp-superplane-api-return-probe.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGINT, interrupted)
        result = probe(json.loads(args.input.read_text()))
        print(json.dumps(result))
        raise SystemExit(0 if result["all_backends_reachable"] else 1)


if __name__ == "__main__":
    main()
