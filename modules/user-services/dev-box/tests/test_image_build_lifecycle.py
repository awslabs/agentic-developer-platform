"""Clone identity, reboot qualification and private Packer failure boundaries."""

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

IMAGE = Path(__file__).resolve().parents[1] / "image"
SPEC = importlib.util.spec_from_file_location("dev_box_image_seal", IMAGE / "seal_image.py")
SEAL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SEAL)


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


def test_base_proves_new_hardened_connection_before_final_upload_and_capture():
    source = (IMAGE / "base.pkr.hcl").read_text()
    assert source.index("cloud-init status --wait") < source.index("sudo bash /tmp/adp-prepare-ssh.sh")
    assert source.index("sudo bash /tmp/adp-prepare-ssh.sh") < source.index("sudo reboot")
    assert "expect_disconnect = true" in source
    assert source.index("sudo reboot") < source.index('pause_before   = "10s"')
    assert source.index('pause_before   = "10s"') < source.index("Hardened SSH reboot and reconnect verified")
    # /tmp is tmpfs: no required finalization script may be uploaded before reboot.
    assert source.index("Hardened SSH reboot and reconnect verified") < source.index('source      = "${path.root}/seal_image.py"')
    assert source.index('source      = "${path.root}/seal_image.py"') < source.index("sudo python3 /tmp/adp-seal-image.py")
    assert source.index("sudo python3 /tmp/adp-seal-image.py") < source.index('post-processor "manifest"')


def test_crew_waits_before_install_and_seals_after_bundle_cleanup():
    source = (IMAGE / "crew.pkr.hcl").read_text()
    assert source.index("cloud-init status --wait") < source.index("sudo install -d")
    assert source.index("sudo rm -rf /var/tmp/adp-crew-inputs") < source.index("sudo python3 /tmp/adp-seal-image.py")
    assert source.index("sudo python3 /tmp/adp-seal-image.py") < source.index('post-processor "manifest"')
    assert "sudo reboot" not in source  # do not boot again after removing launch keys


@pytest.mark.parametrize("case", ["same", "new", "missing-current", "missing-prior", "empty-current", "empty-prior"])
def test_qualification_refuses_unproven_reboot(tmp_path, case):
    source = (IMAGE / "base.pkr.hcl").read_text()
    assert 'inline_shebang = "/bin/sh -eu"' in source
    lines = re.findall(r'^      ("(?:image_|test ).*boot_id.*"),$', source, re.M)
    command = "\n".join(json.loads(line) for line in lines)
    assert len(lines) == 5
    current, prior = tmp_path / "current", tmp_path / "prior"
    if case != "missing-prior":
        prior.write_text("" if case == "empty-prior" else "old-boot\n")
    if case != "missing-current":
        current.write_text("" if case == "empty-current" else "old-boot\n" if case == "same" else "new-boot\n")
    command = command.replace("/proc/sys/kernel/random/boot_id", str(current))
    command = command.replace("/var/tmp/adp-image-pre-reboot-id", str(prior))
    result = subprocess.run(["/bin/sh", "-eu", "-c", command], check=False, capture_output=True)
    assert (result.returncode == 0) is (case == "new")


@pytest.mark.parametrize("message,expected", [
    ("ssh: handshake failed: unable to authenticate", "ssh_authentication_failed"),
    ("ssh: handshake failed: no common algorithm for key exchange", "ssh_algorithm_mismatch"),
    ("read tcp 127.0.0.1:8281: connection reset by peer", "ssh_connection_reset"),
    ("dial tcp 127.0.0.1:8281: connect: connection refused", "ssh_connection_refused"),
    ("ssh: handshake failed: i/o timeout", "ssh_connection_timeout"),
    ("ssh: handshake failed: EOF", "ssh_connection_closed"),
    ("private unrecognized failure", "unclassified"),
])
def test_packer_runs_once_preserves_failure_and_never_prints_private_log(tmp_path, message, expected):
    binary = tmp_path / "packer"
    binary.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys
log = pathlib.Path(os.environ['PACKER_LOG_PATH'])
assert log.stat().st_mode & 0o777 == 0o600
assert log.parent.stat().st_mode & 0o777 == 0o700
assert os.environ['PACKER_LOG'] == '1'
with open(os.environ['CALLS'], 'a') as stream:
    stream.write(json.dumps({'args': sys.argv[1:], 'log': str(log)}) + '\\n')
log.write_text('PRIVATE-KEY-MATERIAL\\n[DEBUG] SSH handshake err: ' + os.environ['FAILURE'] + '\\n')
sys.exit(42)
""")
    binary.chmod(0o755)
    calls = tmp_path / "calls.jsonl"
    result = subprocess.run([sys.executable, str(IMAGE / "run_packer.py"), "-var", "source_ami=ami-example", "crew.pkr.hcl"],
                            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "CALLS": str(calls),
                                 "FAILURE": message + " SECRET-ON-SAME-LINE", "PACKER_LOG_PATH": "/unused"},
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
