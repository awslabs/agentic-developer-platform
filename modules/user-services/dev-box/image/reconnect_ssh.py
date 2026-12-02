#!/usr/bin/env python3
"""Qualify hardened SSH without rebooting the instance or its SSM tunnel."""

import argparse
import ctypes
import ipaddress
import json
import os
from pathlib import Path
import platform
import pwd
import select
import signal
import socket
import subprocess
import sys

PROOF = Path("/var/tmp/adp-image-ssh-before.json")


def _pidfd_syscall(number, *args):
    # Some CPython 3.9 builds lack pidfd wrappers because they were compiled
    # against old headers. The pinned AL2023 x86_64 kernel supports these Linux
    # syscalls; never fall back to signaling an unpinned, recyclable PID.
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise RuntimeError("Pinned process signaling is unavailable on this platform")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    result = libc.syscall(ctypes.c_long(number), *args)
    if result == -1:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def open_process(pid):
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    return _pidfd_syscall(434, ctypes.c_int(pid), ctypes.c_uint(0))


def signal_process(descriptor, sig):
    if hasattr(signal, "pidfd_send_signal"):
        return signal.pidfd_send_signal(descriptor, sig)
    return _pidfd_syscall(424, ctypes.c_int(descriptor), ctypes.c_int(sig), None, ctypes.c_uint(0))


def connection_fields(value, *, hardened=False):
    fields = value.split()
    if (len(fields) != 4 or not fields[1].isdigit()
            or not 0 < int(fields[1]) < 65536 or fields[3] != "22"):
        raise RuntimeError("Expected this builder's loopback SSH connection")
    try:
        client, server = (ipaddress.ip_address(fields[index]) for index in (0, 2))
    except ValueError as error:
        raise RuntimeError("Invalid SSH connection address") from error
    if (client.version != server.version or str(client) not in ("127.0.0.1", "::1")
            or str(server) not in ("127.0.0.1", "::1")
            or hardened and (str(client), str(server)) != ("127.0.0.1", "127.0.0.1")):
        raise RuntimeError("Expected this builder's loopback SSH connection")
    fields[0], fields[2] = str(client), str(server)
    return fields


def process(proc, pid):
    raw = (proc / str(pid) / "stat").read_text()
    before, _, after = raw.rpartition(")")
    fields = after.split()
    if int(before.split("(", 1)[0]) != pid:
        raise RuntimeError("SSH process identity changed")
    status = (proc / str(pid) / "status").read_text().splitlines()
    uids = next(line.split()[1:] for line in status if line.startswith("Uid:"))
    return {"pid": pid, "name": before.split("(", 1)[1], "ppid": int(fields[1]),
            "start": int(fields[19]), "uids": [int(uid) for uid in uids]}


def socket_inode(proc, pid, connection):
    owned = set()
    for fd in (proc / str(pid) / "fd").iterdir():
        try:
            link = os.readlink(fd)
        except FileNotFoundError:
            continue
        if link.startswith("socket:[") and link.endswith("]"):
            owned.add(link[8:-1])

    ipv6 = ":" in connection[0]

    def endpoint(value):
        address, port = value.split(":")
        raw = bytes.fromhex(address)
        # procfs prints each native 32-bit word in host byte order, including
        # all four words of an IPv6 address. Do not reverse the full 16 bytes.
        if sys.byteorder == "little":
            raw = b"".join(raw[index:index + 4][::-1] for index in range(0, len(raw), 4))
        family = socket.AF_INET6 if ipv6 else socket.AF_INET
        return [str(ipaddress.ip_address(socket.inet_ntop(family, raw))), str(int(port, 16))]

    matches = []
    table = "tcp6" if ipv6 else "tcp"
    for line in (proc / str(pid) / "net" / table).read_text().splitlines()[1:]:
        fields = line.split()
        if (len(fields) >= 10 and fields[3] == "01" and fields[9] in owned
                and endpoint(fields[1]) == connection[2:] and endpoint(fields[2]) == connection[:2]):
            matches.append(fields[9])
    if len(matches) != 1:
        raise RuntimeError("Ancestor does not own the exact established SSH connection")
    return matches[0]


def session(proc, pid, uid, connection):
    fields = connection_fields(connection)
    seen = set()
    for _ in range(32):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        current = process(proc, pid)
        if current["name"] in ("sshd", "sshd-session") and current["uids"] == [uid] * 4:
            current["socket"] = socket_inode(proc, pid, fields)
            current["connection"] = " ".join(fields)
            return current
        pid = current["ppid"]
    raise RuntimeError("No ec2-user SSH session in this provisioner's ancestry")


def hardened_daemon(run):
    run(["systemctl", "is-active", "--quiet", "sshd"], check=True)
    result = run(["/usr/sbin/sshd", "-T", "-C", "user=ec2-user,addr=127.0.0.1,host=localhost"],
                 check=True, capture_output=True, text=True)
    settings = result.stdout.splitlines()
    for required in ("passwordauthentication no", "permitrootlogin no", "allowusers ec2-user",
                     "pubkeyauthentication yes", "permittunnel no"):
        if required not in settings:
            raise RuntimeError("Hardened SSH settings differ")
    listeners = [line for line in settings if line.startswith("listenaddress ")]
    if listeners not in (["listenaddress 127.0.0.1:22"], ["listenaddress 127.0.0.1"]):
        raise RuntimeError("SSH must listen only on IPv4 loopback")
    if not any(line.split()[1:2] == ["/opt/aws/bin/eic_run_authorized_keys"]
               for line in settings if line.startswith("authorizedkeyscommand ")):
        raise RuntimeError("EC2 Instance Connect authorization is missing")


def reconnect(action, connection, *, proc=Path("/proc"), proof=PROOF, pid=None, uid=None,
              run=subprocess.run, open_pidfd=open_process, send_signal=signal_process):
    pid = os.getpid() if pid is None else pid
    uid = pwd.getpwnam("ec2-user").pw_uid if uid is None else uid
    original = session(proc, pid, uid, connection)
    if action == "verify":
        connection_fields(connection, hardened=True)
        previous = json.loads(proof.read_text())
        if ((original["pid"], original["start"]) == (previous["pid"], previous["start"])
                or original["socket"] == previous["socket"]):
            raise RuntimeError("Packer did not establish a new SSH connection and session")
        hardened_daemon(run)
        if session(proc, pid, uid, connection) != original:
            raise RuntimeError("SSH session changed during verification")
        proof.unlink()
        print("Hardened SSH restart and new connection verified")
        return
    if action != "restart":
        raise ValueError("Unsupported SSH qualification action")

    # A pidfd pins this exact process even if its PID is later recycled. The
    # daemon's KillMode=process preserves this session and the separate SSM agent.
    # Revalidate ancestry, uid, start time and socket before signaling it.
    descriptor = open_pidfd(original["pid"])
    try:
        if session(proc, pid, uid, connection) != original:
            raise RuntimeError("SSH session changed before restart")
        mode = run(["systemctl", "show", "--property=KillMode", "--value", "sshd"],
                   check=True, capture_output=True, text=True)
        if mode.stdout.strip() != "process":
            raise RuntimeError("SSH daemon restart would not preserve this session")
        run(["systemctl", "restart", "sshd"], check=True)
        hardened_daemon(run)
        if session(proc, pid, uid, connection) != original:
            raise RuntimeError("SSH session changed before disconnect")
        descriptor_file = os.open(proof, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor_file, "w") as stream:
            json.dump(original, stream)
        send_signal(descriptor, signal.SIGTERM)
        # Do not return success while the old connection could still accept a
        # channel. Usually SSH disconnects this helper first; pidfd readiness
        # also proves termination if the helper survives its SSH parent.
        if not select.select([descriptor], [], [], 30)[0]:
            raise RuntimeError("Verified SSH session did not terminate")
    finally:
        os.close(descriptor)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("restart", "verify"))
    parser.add_argument("--connection", required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("SSH qualification must run as root on the builder")
    reconnect(args.action, args.connection)
