"""Clone identity, reboot qualification and private Packer failure boundaries."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

IMAGE = Path(__file__).resolve().parents[1] / "image"
SPEC = importlib.util.spec_from_file_location("dev_box_image_seal", IMAGE / "seal_image.py")
SEAL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SEAL)
SSH_SPEC = importlib.util.spec_from_file_location("dev_box_ssh_reconnect", IMAGE / "reconnect_ssh.py")
SSH = importlib.util.module_from_spec(SSH_SPEC)
SSH_SPEC.loader.exec_module(SSH)


@pytest.fixture
def guest(tmp_path):
    files = {
        "etc/machine-id": "builder-machine-id\n",
        "var/lib/dbus/machine-id": "builder-machine-id\n",
        "var/lib/cloud/instances/i-builder/sem/config_ssh": "completed",
        "var/lib/cloud/seed/nocloud/meta-data": "instance-id: i-builder",
        "etc/ssh/ssh_host_ed25519_key": "builder-host-private-key",
        "etc/ssh/ssh_host_ed25519_key.pub": "builder-host-public-key",
        "home/ec2-user/.ssh/authorized_keys": "temporary-builder-launch-key",
        "root/.ssh/authorized_keys": "disabled-root-launch-key",
        "etc/ssh/sshd_config.d/00-adp-dev-box.conf": "ListenAddress 127.0.0.1\n",
        "home/ec2-user/.codex/config.toml": "model_provider = 'adp-shell'",
        "opt/adp/crew/current/profile.json": '{"revision":"crew-v1"}',
    }
    for name, contents in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    (tmp_path / "var/lib/cloud/instance").symlink_to("instances/i-builder")
    return tmp_path


def cleaner(root, calls, *, fail=None, incomplete=False):
    def run(args, *, check):
        assert check is True
        calls.append(args)
        if args[1] == fail:
            raise subprocess.CalledProcessError(1, args)
        if args[1] == "clean" and not incomplete:
            shutil.rmtree(root / "var/lib/cloud")
    return run


def test_sealed_clone_has_no_builder_identity_or_keys_and_preserves_guest(guest):
    retained = ["etc/ssh/sshd_config.d/00-adp-dev-box.conf", "home/ec2-user/.codex/config.toml",
                "opt/adp/crew/current/profile.json"]
    before = {name: (guest / name).read_bytes() for name in retained}
    calls = []
    SEAL.seal(guest, cleaner(guest, calls))
    assert calls == [["cloud-init", "status", "--wait"], ["cloud-init", "clean", "--logs", "--seed"]]
    assert not (guest / "var/lib/cloud").exists()
    assert (guest / "etc/machine-id").read_text() == "uninitialized\n"
    assert (guest / "etc/machine-id").stat().st_mode & 0o777 == 0o444
    assert os.readlink(guest / "var/lib/dbus/machine-id") == "/etc/machine-id"
    assert not list((guest / "etc/ssh").glob("ssh_host_*"))
    assert not (guest / "home/ec2-user/.ssh/authorized_keys").exists()
    assert not (guest / "root/.ssh/authorized_keys").exists()
    assert before == {name: (guest / name).read_bytes() for name in retained}


@pytest.mark.parametrize("fail", ["status", "clean"])
def test_cloud_init_failure_stops_before_identity_or_key_removal(guest, fail):
    calls = []
    with pytest.raises(subprocess.CalledProcessError):
        SEAL.seal(guest, cleaner(guest, calls, fail=fail))
    assert len(calls) == (1 if fail == "status" else 2)
    assert (guest / "etc/machine-id").read_text() == "builder-machine-id\n"
    assert (guest / "home/ec2-user/.ssh/authorized_keys").read_text() == "temporary-builder-launch-key"


def test_residual_cache_cannot_be_published_as_sealed(guest):
    with pytest.raises(RuntimeError, match="not completely cleaned"):
        SEAL.seal(guest, cleaner(guest, [], incomplete=True))
    assert (guest / "etc/machine-id").read_text() == "builder-machine-id\n"
    assert (guest / "etc/ssh/ssh_host_ed25519_key").exists()


def test_machine_id_link_is_replaced_without_writing_its_target(guest):
    shared = guest / "retained-file"
    shared.write_text("retained")
    machine_id = guest / "etc/machine-id"
    machine_id.unlink()
    machine_id.symlink_to(shared)
    shutil.rmtree(guest / "var/lib/dbus")
    SEAL.seal(guest, cleaner(guest, []))
    assert shared.read_text() == "retained"
    assert not machine_id.is_symlink()
    assert machine_id.read_text() == "uninitialized\n"
    assert not (guest / "var/lib/dbus").exists()


def test_base_proves_new_hardened_connection_without_rebooting_ssm():
    source = (IMAGE / "base.pkr.hcl").read_text()
    assert source.index("cloud-init status --wait") < source.index("sudo bash /tmp/adp-prepare-ssh.sh")
    assert source.index("sudo bash /tmp/adp-prepare-ssh.sh") < source.index("adp-reconnect-ssh.py restart")
    assert "expect_disconnect = true" in source
    assert "sudo reboot" not in source
    assert source.index("adp-reconnect-ssh.py restart") < source.index("adp-reconnect-ssh.py verify")
    assert source.index("adp-reconnect-ssh.py verify") < source.index('source      = "${path.root}/seal_image.py"')
    assert source.index('source      = "${path.root}/seal_image.py"') < source.index("sudo python3 /tmp/adp-seal-image.py")
    assert source.index("sudo python3 /tmp/adp-seal-image.py") < source.index('post-processor "manifest"')


def test_crew_waits_before_install_and_seals_after_bundle_cleanup():
    source = (IMAGE / "crew.pkr.hcl").read_text()
    assert source.index("cloud-init status --wait") < source.index("sudo install -d")
    assert source.index("sudo rm -rf /var/tmp/adp-crew-inputs") < source.index("sudo python3 /tmp/adp-seal-image.py")
    assert (source.index("sudo python3 /tmp/adp-seal-image.py")
            < source.index("sudo rm -f /tmp/adp-seal-image.py")
            < source.index('post-processor "manifest"'))
    assert "sudo reboot" not in source  # do not boot again after removing launch keys


CONNECTION = "127.0.0.1 12345 127.0.0.1 22"
SETTINGS = "\n".join(("passwordauthentication no", "permitrootlogin no", "allowusers ec2-user",
                       "pubkeyauthentication yes", "permittunnel no", "listenaddress 127.0.0.1:22",
                       "authorizedkeyscommand /opt/aws/bin/eic_run_authorized_keys %u %f"))


def proc_entry(proc, pid, name, ppid, *, uid=1000, start=200, inode="8001", port=12345, ipv6=False):
    target = proc / str(pid)
    target.mkdir(exist_ok=True)
    fields = ["S", str(ppid), *(["0"] * 17), str(start)]
    (target / "stat").write_text(f"{pid} ({name}) " + " ".join(fields))
    (target / "status").write_text("Uid:\t" + "\t".join([str(uid)] * 4) + "\n")
    (target / "fd").mkdir(exist_ok=True)
    fd = target / "fd/3"
    fd.unlink(missing_ok=True)
    fd.symlink_to(f"socket:[{inode}]")
    (target / "net").mkdir(exist_ok=True)
    address = "00000000000000000000000001000000" if ipv6 else "0100007F"
    table = "tcp6" if ipv6 else "tcp"
    (target / "net" / table).write_text("header\n" +
        f"0: {address}:0016 {address}:{port:04X} 01 00000000:00000000 00:00000000 00000000 {uid} 0 {inode} 1\n")


@pytest.fixture
def ssh_guest(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    for pid, name, ppid, uid in ((400, "python3", 300, 0), (300, "sudo", 200, 0),
                                (200, "sh", 100, 1000), (100, "sshd", 99, 1000),
                                (99, "sshd", 1, 0), (101, "sshd", 99, 1000)):
        proc_entry(proc, pid, name, ppid, uid=uid)
    calls, pinned, signals = [], [], []

    def run(args, **kwargs):
        assert kwargs["check"] is True
        calls.append(args)
        return SimpleNamespace(stdout="process\n" if args[1] == "show" else SETTINGS)

    def open_pidfd(pid):
        pinned.append(pid)
        return os.open("/dev/null", os.O_RDONLY)

    inputs = {"proc": proc, "pid": 400, "uid": 1000, "proof": tmp_path / "proof.json",
              "run": run, "open_pidfd": open_pidfd, "send_signal": lambda fd, sig: signals.append(sig)}
    return inputs, calls, pinned, signals


@pytest.mark.parametrize("name", ["sshd", "sshd-session"])
@pytest.mark.parametrize("ipv6", [False, True])
def test_reconnect_pins_and_signals_only_exact_ancestor_then_proves_new_connection(ssh_guest, name, ipv6):
    inputs, calls, pinned, signals = ssh_guest
    proc_entry(inputs["proc"], 100, name, 99, ipv6=ipv6)
    before_connection = "::1 12345 ::1 22" if ipv6 else CONNECTION
    SSH.reconnect("restart", before_connection, **inputs)
    assert pinned == [100]  # unrelated ec2-user SSH session 101 must not be touched
    assert signals == [signal.SIGTERM]
    assert inputs["proof"].stat().st_mode & 0o777 == 0o600
    assert json.loads(inputs["proof"].read_text())["socket"] == "8001"
    assert [args for args in calls if args[0] == "systemctl"] == [
        ["systemctl", "show", "--property=KillMode", "--value", "sshd"],
        ["systemctl", "restart", "sshd"], ["systemctl", "is-active", "--quiet", "sshd"]]
    proc_entry(inputs["proc"], 200, "sh", 101)
    proc_entry(inputs["proc"], 101, name, 99, start=201, inode="8002")
    # A kernel may reuse a TCP tuple; the process start + actual socket inode
    # must still prove a new connection rather than trusting a changed string.
    SSH.reconnect("verify", CONNECTION, **inputs)
    assert not inputs["proof"].exists()
    assert signals == [signal.SIGTERM]


@pytest.mark.parametrize("connection", [
    "10.0.0.1 12345 127.0.0.1 22", "127.0.0.1 12345 10.0.0.1 22",
    "::2 12345 ::1 22", "::1 12345 ::2 22", "::1 12345 127.0.0.1 22",
    "127.0.0.1 12345 ::1 22", "::ffff:127.0.0.1 12345 ::ffff:127.0.0.1 22",
])
def test_non_loopback_and_mixed_family_cannot_select_a_session(ssh_guest, connection):
    inputs, calls, pinned, signals = ssh_guest
    with pytest.raises(RuntimeError):
        SSH.reconnect("restart", connection, **inputs)
    assert calls == pinned == signals == []


def test_ipv6_before_connection_requires_exact_ipv6_socket(ssh_guest):
    inputs, calls, pinned, signals = ssh_guest
    proc_entry(inputs["proc"], 100, "sshd-session", 99, ipv6=True)
    tcp6 = inputs["proc"] / "100/net/tcp6"
    tcp6.write_text(tcp6.read_text().replace("00000000000000000000000001000000:3039",
                                           "00000000000000000000000002000000:3039"))
    with pytest.raises(RuntimeError, match="exact established"):
        SSH.reconnect("restart", "::1 12345 ::1 22", **inputs)
    assert calls == pinned == signals == []


def test_after_connection_must_be_ipv4_even_with_new_ipv6_session(ssh_guest):
    inputs, _, _, _ = ssh_guest
    SSH.reconnect("restart", CONNECTION, **inputs)
    proc_entry(inputs["proc"], 100, "sshd-session", 99, start=201, inode="8002", ipv6=True)
    with pytest.raises(RuntimeError, match="loopback SSH"):
        SSH.reconnect("verify", "::1 12345 ::1 22", **inputs)
    assert inputs["proof"].exists()


@pytest.mark.parametrize("family,address", [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")])
def test_socket_inode_matches_real_kernel_loopback_connection(family, address):
    with socket.socket(family) as listener, socket.socket(family) as client:
        listener.bind((address, 0))
        listener.listen(1)
        client.connect(listener.getsockname())
        server, _ = listener.accept()
        with server:
            connection = [address, str(client.getsockname()[1]), address, str(server.getsockname()[1])]
            inode = SSH.socket_inode(Path("/proc"), os.getpid(), connection)
            assert os.readlink(f"/proc/self/fd/{server.fileno()}") == f"socket:[{inode}]"


@pytest.mark.parametrize("case", ["wrong-user", "not-ancestor", "wrong-socket", "not-established", "forged-connection"])
def test_unverified_connection_cannot_restart_or_signal_sshd(ssh_guest, case):
    inputs, calls, pinned, signals = ssh_guest
    proc = inputs["proc"]
    connection = CONNECTION
    if case == "wrong-user":
        proc_entry(proc, 100, "sshd", 99, uid=2000)
    elif case == "not-ancestor":
        proc_entry(proc, 200, "sh", 1)
    elif case == "wrong-socket":
        (proc / "100/fd/3").unlink()
        (proc / "100/fd/3").symlink_to("socket:[9999]")
    elif case == "not-established":
        path = proc / "100/net/tcp"
        path.write_text(path.read_text().replace(" 01 ", " 06 "))
    else:
        connection = "127.0.0.1 9999 127.0.0.1 22"
    with pytest.raises(RuntimeError):
        SSH.reconnect("restart", connection, **inputs)
    assert calls == pinned == signals == []
    assert not inputs["proof"].exists()


@pytest.mark.parametrize("case", ["pid-reused", "socket-changed", "restart-failed", "wrong-kill-mode", "unhardened"])
def test_changed_process_or_daemon_failure_never_signals_a_session(ssh_guest, case):
    inputs, calls, pinned, signals = ssh_guest
    original_run = inputs["run"]

    def run(args, **kwargs):
        if args[1] == "show" and case == "wrong-kill-mode":
            return SimpleNamespace(stdout="control-group\n")
        if args[1] == "restart":
            if case == "pid-reused":
                proc_entry(inputs["proc"], 100, "sshd", 99, start=999)
            if case == "socket-changed":
                proc_entry(inputs["proc"], 100, "sshd", 99, inode="9999")
            if case == "restart-failed":
                raise subprocess.CalledProcessError(1, args)
        result = original_run(args, **kwargs)
        if args[0] == "/usr/sbin/sshd" and case == "unhardened":
            result.stdout = SETTINGS + "\nlistenaddress 0.0.0.0:22\n"
        return result

    inputs["run"] = run
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        SSH.reconnect("restart", CONNECTION, **inputs)
    assert pinned == [100]
    assert signals == []
    assert not inputs["proof"].exists()


@pytest.mark.parametrize("case", ["same-session", "same-socket", "missing-proof"])
def test_verify_requires_new_process_and_actual_socket(ssh_guest, case):
    inputs, _, _, signals = ssh_guest
    SSH.reconnect("restart", CONNECTION, **inputs)
    if case == "same-socket":
        proc_entry(inputs["proc"], 100, "sshd-session", 99, start=201)
    elif case == "missing-proof":
        inputs["proof"].unlink()
    with pytest.raises((RuntimeError, FileNotFoundError)):
        SSH.reconnect("verify", CONNECTION, **inputs)
    assert signals == [signal.SIGTERM]


def test_pidfd_fallback_signals_only_an_owned_local_child(monkeypatch):
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    monkeypatch.delattr(signal, "pidfd_send_signal", raising=False)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    descriptor = None
    try:
        descriptor = SSH.open_process(child.pid)
        SSH.signal_process(descriptor, signal.SIGTERM)
        assert child.wait(timeout=5) == -signal.SIGTERM
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)


@pytest.mark.parametrize("marker", ["SSH handshake err:", "reconnection error:", "Error uploading script:"])
@pytest.mark.parametrize("message,expected", [
    ("ssh: handshake failed: unable to authenticate", "ssh_authentication_failed"),
    ("ssh: handshake failed: no common algorithm for key exchange", "ssh_algorithm_mismatch"),
    ("read tcp 127.0.0.1:8281: connection reset by peer", "ssh_connection_reset"),
    ("dial tcp 127.0.0.1:8281: connect: connection refused", "ssh_connection_refused"),
    ("ssh: handshake failed: i/o timeout", "ssh_connection_timeout"),
    ("Timeout during SSH handshake", "ssh_connection_timeout"),
    ("ssh: handshake failed: EOF", "ssh_connection_closed"),
    ("private unrecognized failure", "unclassified"),
])
def test_packer_runs_once_preserves_failure_and_never_prints_private_log(tmp_path, message, expected, marker):
    binary = tmp_path / "packer"
    binary.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys
log = pathlib.Path(os.environ['PACKER_LOG_PATH'])
assert log.stat().st_mode & 0o777 == 0o600
assert log.parent.stat().st_mode & 0o777 == 0o700
assert os.environ['PACKER_LOG'] == '1'
with open(os.environ['CALLS'], 'a') as stream:
    stream.write(json.dumps({'args': sys.argv[1:], 'log': str(log)}) + '\\n')
log.write_text('PRIVATE-KEY-MATERIAL\\n[DEBUG] ' + os.environ['ERROR_MARKER'] + ' ' + os.environ['FAILURE'] + '\\n')
sys.exit(42)
""")
    binary.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    result = subprocess.run([sys.executable, str(IMAGE / "run_packer.py"), "-var", "source_ami=ami-example", "crew.pkr.hcl"],
                            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "CALLS": str(calls),
                                 "FAILURE": message + " SECRET-ON-SAME-LINE", "ERROR_MARKER": marker,
                                 "PACKER_LOG_PATH": "/unused"},
                            capture_output=True, text=True)
    assert result.returncode == 42
    assert result.stdout == ""
    assert result.stderr == f"Packer failure categories: {expected}\n"
    actual = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(actual) == 1
    assert actual[0]["args"] == ["build", "-color=false", "-var", "source_ami=ami-example", "crew.pkr.hcl"]
    assert not Path(actual[0]["log"]).parent.exists()


def test_packer_diagnostics_only_scan_bounded_tail(tmp_path):
    spec = importlib.util.spec_from_file_location("dev_box_packer", IMAGE / "run_packer.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    log = tmp_path / "log"
    log.write_text("SSH handshake err: unable to authenticate\n" + "x" * (1024 * 1024) + "\nSSH handshake err: EOF\n")
    assert module.failure_categories(log) == ["ssh_connection_closed"]


@pytest.mark.parametrize("succeeding", [None, "0"])
def test_failed_build_never_reads_stale_manifest_or_publishes_image_pins(tmp_path, succeeding):
    spec = yaml.safe_load((IMAGE / "buildspec.yml").read_text())
    commands = spec["phases"]["post_build"]["commands"][0]
    binary = tmp_path / "aws"
    binary.write_text('#!/bin/sh\ntouch "$UNEXPECTED_WRITE"\nexit 99\n')
    binary.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "UNEXPECTED_WRITE": str(tmp_path / "write")}
    env.pop("CODEBUILD_BUILD_SUCCEEDING", None)
    if succeeding is not None:
        env["CODEBUILD_BUILD_SUCCEEDING"] = succeeding
    result = subprocess.run(["bash", "-c", commands], capture_output=True, text=True, env=env)
    assert result.returncode == 1
    assert result.stderr == "Image build failed; no image pins published\n"
    assert not (tmp_path / "write").exists()
