"""Exercise installed hybrid init and a test-only SSM command in offline systemd."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, "/opt/superplane/node-runtime")

from check_hybrid_isolated import check, checked


def approved_file(path, expected, *, limit):
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("reviewed file digest required")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("reviewed fixture unavailable")
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected:
        raise ValueError("reviewed fixture differs")
    return content


def agent_pid():
    response = checked(
        ["systemctl", "show", "amazon-ssm-agent.service", "--property=MainPID"]
    )
    active = checked(["systemctl", "is-active", "amazon-ssm-agent.service"])
    match = re.fullmatch(r"MainPID=([1-9][0-9]{0,8})", response.stdout.strip())
    if (
        response.returncode
        or active.returncode
        or active.stdout.strip() != "active"
        or match is None
        or os.readlink("/proc/" + match.group(1) + "/exe")
        != "/usr/bin/amazon-ssm-agent"
    ):
        raise ValueError("installed SSM agent is not active")
    return int(match.group(1))


def run(options):
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,255}", options.expected_node_uid):
        raise ValueError("reviewed test node identity required")
    if not options.manifest.is_absolute():
        raise ValueError("absolute reviewed manifest path required")
    if {entry.name for entry in Path("/sys/class/net").iterdir()} != {"lo"}:
        raise ValueError("isolated container must have no external network")
    if any(
        key.startswith("AWS_") and key != "AWS_EC2_METADATA_DISABLED"
        for key in os.environ
    ):
        raise ValueError("isolated container has AWS environment")
    check(
        Path("/usr/bin/superplane-hybrid-nodeadm"),
        options.nodeadm_sha256,
        options.descriptor,
        options.descriptor_sha256,
    )
    approved_file(options.manifest, options.manifest_sha256, limit=8 * 1024 * 1024)
    config = approved_file(options.config, options.config_sha256, limit=16384)
    approved_file(options.fixture, options.fixture_sha256, limit=1024 * 1024)
    original_pid = agent_pid()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("AWS_")
    }
    environment["AWS_EC2_METADATA_DISABLED"] = "true"
    begin = subprocess.run(
        [str(options.fixture), "begin", options.config_sha256],
        capture_output=True,
        check=False,
        timeout=30,
        env=environment,
    )
    command_id = begin.stdout.decode("ascii", errors="replace").strip()
    if begin.returncode or not re.fullmatch(r"[a-f0-9-]{36}", command_id):
        raise ValueError("test-only SSM command was not started")
    descriptor = os.memfd_create("isolated-hybrid-config", os.MFD_CLOEXEC)
    try:
        os.write(descriptor, config)
        os.lseek(descriptor, 0, os.SEEK_SET)
        result = subprocess.run(
            [
                "/usr/bin/superplane-hybrid-nodeadm",
                "init",
                "--config-source",
                f"file:///proc/self/fd/{descriptor}",
                "--private-mode",
                "--manifest-override",
                options.manifest.as_uri(),
            ],
            pass_fds=(descriptor,),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=360,
            env=environment,
        )
    finally:
        os.close(descriptor)
    if result.returncode:
        raise ValueError("installed hybrid nodeadm init did not complete")
    current_pid = agent_pid()
    kubelet = checked(["systemctl", "is-active", "kubelet.service"])
    if (
        original_pid == current_pid
        or kubelet.returncode
        or kubelet.stdout.strip() != "active"
    ):
        raise ValueError("installed init did not restart SSM or start kubelet")
    finish = subprocess.run(
        [str(options.fixture), "finish", command_id],
        capture_output=True,
        check=False,
        timeout=30,
        env=environment,
    )
    try:
        receipt = json.loads(finish.stdout)
    except (ValueError, UnicodeError):
        raise ValueError("test-only SSM observation unavailable") from None
    if (
        finish.returncode
        or not isinstance(receipt, dict)
        or set(receipt) != {"command_id", "agent_pid", "node_uid", "result"}
        or receipt["command_id"] != command_id
        or receipt["agent_pid"] != current_pid
        or receipt["result"] != "completed-after-restart"
        or receipt["node_uid"] != options.expected_node_uid
    ):
        raise ValueError("SSM command or original node identity unverified")
    return {"node_uid": receipt["node_uid"], "ssm_command_id": command_id}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nodeadm-sha256", required=True)
    parser.add_argument("--descriptor", type=Path, required=True)
    parser.add_argument("--descriptor-sha256", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--config-sha256", required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--fixture-sha256", required=True)
    parser.add_argument("--expected-node-uid", required=True)
    result = run(parser.parse_args())
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
