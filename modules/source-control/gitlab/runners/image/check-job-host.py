"""Offline checks on a disposable boot of the final AMI, before any admission.

The controller embeds this source and the reviewed local image checker in
credential-free user data. Nothing here starts SSM, changes the firewall,
creates a readiness marker, pulls images or connects to GitLab.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import types

PREFIX = "ADP_AMI_CHECK_V1:"


class CheckError(ValueError):
    pass


def require(value, reason):
    if not value:
        raise CheckError(reason)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def command(args, run=subprocess.run):
    result = run(args, capture_output=True, timeout=90, check=False)
    require(result.returncode == 0, "host_command_failed")
    return result.stdout.decode().strip()


def pristine(binding, root=Path("/"), run=subprocess.run):
    """Inspect before any Docker/service action; never remove residue to pass."""
    path = lambda name: root / name.lstrip("/")
    marker = path("/var/lib/adp-image-build/sanitized")
    require(marker.is_file() and not marker.is_symlink()
            and marker.read_text() == "ssm-stopped-and-builder-state-removed\n", "scrub_marker_missing")
    forbidden = ["/root/.aws", "/root/.docker", "/home/ec2-user/.aws", "/home/ec2-user/.docker",
                 "/var/lib/amazon/ssm", "/var/log/amazon/ssm", "/etc/amazon/ssm/amazon-ssm-agent.json",
                 "/run/adp-gitlab-image-builder", "/tmp/adp-job-host-runtime.json"]
    require(all(not path(name).exists() and not path(name).is_symlink() for name in forbidden), "builder_residue_present")
    for name in ("/root/.ssh/authorized_keys", "/home/ec2-user/.ssh/authorized_keys"):
        target = path(name)
        require(not target.is_symlink() and (not target.exists() or not target.read_bytes().strip()), "provisioning_key_retained")
    mask = run(["systemctl", "is-enabled", "amazon-ssm-agent.service"], capture_output=True, timeout=10, check=False)
    active = run(["systemctl", "is-active", "amazon-ssm-agent.service"], capture_output=True, timeout=10, check=False)
    require(mask.stdout.strip() == b"masked" and active.stdout.strip() == b"inactive", "ssm_not_pristinely_masked")
    instance_id = path("/sys/devices/virtual/dmi/id/board_asset_tag").read_text().strip()
    require(re.fullmatch(r"i-[0-9a-f]{17}", instance_id), "instance_identity_unavailable")
    machine = path("/etc/machine-id")
    require(machine.is_file() and not machine.is_symlink()
            and re.fullmatch(r"[0-9a-f]{32}\n?", machine.read_text()), "machine_identity_invalid")
    identity = binding["builder_identity"]
    require(digest(machine) != identity["machine_id_sha256"], "builder_machine_identity_retained")
    dbus = path("/var/lib/dbus/machine-id")
    require(not dbus.exists() or digest(dbus) == digest(machine), "stale_dbus_identity")
    keys = sorted(digest(key) for key in path("/etc/ssh").glob("ssh_host_*_key.pub"))
    require(keys and not set(keys) & set(identity["ssh_host_public_key_sha256"]), "builder_host_key_retained")
    require(path("/var/lib/cloud/data/instance-id").read_text().strip() == instance_id, "stale_cloud_instance")
    require({p.name for p in path("/var/lib/cloud/instances").iterdir()} == {instance_id}, "builder_cloud_cache_retained")
    require(not path("/run/adp-job-ready").exists(), "job_admission_already_open")
    for target, expected in (("/usr/local/libexec/adp-job-host", binding["bootstrap_sha256"]),
                             ("/usr/local/libexec/adp-job-images", binding["image_verifier_sha256"])):
        require(digest(path(target)) == expected, "baked_source_mismatch")
    return {"instance_id": instance_id, "machine_id_sha256": digest(machine),
            "ssh_host_public_key_sha256": keys, "scrub_marker_verified": True,
            "builder_residue_absent": True, "ssm_masked_inactive": True,
            "cloud_instance_is_current": True, "admission_closed": True}


def emit(binding, stage, status, data, boot_id, instance_id):
    record = {"schema_version": 1, "binding_sha256": binding["binding_sha256"],
              "operation_id": binding["operation_id"], "source_revision": binding["source_revision"],
              "instance_id": instance_id, "boot_id": boot_id, "observed_at_unix_ns": time.time_ns(),
              "stage": stage, "status": status, "data": data}
    line = PREFIX + base64.b64encode(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).decode() + "\n"
    with open("/dev/console", "w") as stream:
        stream.write(line)
        stream.flush()


def wait_for_daemons(run=subprocess.run, monotonic=time.monotonic, sleep=time.sleep):
    # cloud-final has no ordering dependency on Docker. Wait for the ordinary
    # boot units; never start/reconfigure a failed daemon to make a probe pass.
    deadline = monotonic() + 90
    while True:
        checks = [["systemctl", "is-active", "--quiet", name] for name in
                  ("docker.service", "adp-job-firewall.service")]
        checks.append(["/usr/local/libexec/adp-job-host", "--network-verify"])
        if all(run(args, capture_output=True, timeout=10, check=False).returncode == 0 for args in checks):
            return
        require(monotonic() < deadline, "automatic_daemon_startup_timeout")
        sleep(2)


def main(binding, checker_source):
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    instance_id = Path("/sys/devices/virtual/dmi/id/board_asset_tag").read_text().strip()
    stage = "pristine"
    try:
        require(os.geteuid() == 0, "root_required")
        observed = pristine(binding)
        emit(binding, stage, "passed", observed, boot_id, instance_id)
        require(hashlib.sha256(checker_source.encode()).hexdigest() == binding["image_checker_sha256"], "image_checker_mismatch")
        checker = types.ModuleType("reviewed_image_checker")
        exec(compile(checker_source, "reviewed_image_checker", "exec"), checker.__dict__)
        stage = "daemon_readiness"
        wait_for_daemons()
        rounds = []
        for stage in ("after_boot", "after_docker_restart"):
            if stage == "after_docker_restart":
                command(["systemctl", "restart", "docker.service"])
            command(["/usr/local/libexec/adp-job-host", "--network-verify"])
            require(not Path("/run/adp-job-ready").exists(), "job_admission_opened")
            command(["python3", "/usr/local/libexec/adp-job-images", binding["job_image"], binding["helper_image"]])
            require(command(["docker", "ps", "-aq"]) == "", "unexpected_container")
            result = checker.check(binding["job_image"], binding["helper_image"])
            require(command(["docker", "ps", "-aq"]) == "", "test_container_retained")
            require(command(["docker", "volume", "ls", "-q"]) == "", "test_volume_retained")
            result.update(stage=stage, exact_local_digests_verified=True, firewall_verified=True, admission_closed=True)
            rounds.append(result)
        # The pristine check must still pass after exercising Docker.
        pristine(binding)
        emit(binding, "complete", "passed", {"rounds": rounds,
             "docker_engine_version": command(["docker", "version", "--format", "{{.Server.Version}}"]),
             "post_snapshot_boot_verified": True, "live_qualified": False}, boot_id, instance_id)
    except Exception as error:
        # Never export arbitrary exceptions, command output or filesystem content.
        emit(binding, "complete", "failed", {"failed_stage": stage,
             "reason": str(error) if isinstance(error, CheckError) else type(error).__name__,
             "post_snapshot_boot_verified": False, "live_qualified": False}, boot_id, instance_id)
        raise SystemExit(1) from None
