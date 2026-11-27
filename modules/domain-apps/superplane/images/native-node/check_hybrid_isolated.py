"""Run inside an isolated, offline systemd image with reviewed hybrid components."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, "/opt/superplane/node-runtime")


def checked(arguments, *, timeout=15):
    return subprocess.run(
        arguments,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("AWS_", "ECS_"))
        },
    )


def check(binary, approved_digest, descriptor_path, descriptor_digest):
    import node_runner

    if os.geteuid() != 0 or Path("/proc/1/comm").read_text().strip() != "systemd":
        raise ValueError("isolated systemd PID 1 and root required")
    if not all(
        node_runner.HEX.fullmatch(value)
        for value in (approved_digest, descriptor_digest)
    ):
        raise ValueError("approved image descriptor and binary digests required")
    raw = descriptor_path.read_bytes()
    if len(raw) > 2000 or hashlib.sha256(raw).hexdigest() != descriptor_digest:
        raise ValueError("approved image descriptor differs")
    descriptor = node_runner.decode_json(raw)
    if (
        not isinstance(descriptor, dict)
        or set(descriptor)
        != {
            "version",
            "runtime_manifest",
            "bootstrap_wrapper_sha256",
            "probe_wrapper_sha256",
            "hybrid_artifacts",
        }
        or descriptor["version"] != 1
        or raw.decode() != node_runner.canonical(descriptor)
        or not isinstance(descriptor["hybrid_artifacts"], dict)
        or set(descriptor["hybrid_artifacts"])
        != {"nodeadm_commit", "nodeadm_sha256", "wrapper_sha256"}
        or descriptor["hybrid_artifacts"]["nodeadm_sha256"] != approved_digest
        or descriptor["hybrid_artifacts"]["nodeadm_commit"]
        != node_runner.HYBRID_NODEADM_COMMIT
    ):
        raise ValueError("approved hybrid image descriptor unavailable")
    contract = {
        "purpose": "hybrid-bootstrap",
        "runtime_manifest": descriptor["runtime_manifest"],
        "wrapper_sha256": descriptor["hybrid_artifacts"]["wrapper_sha256"],
        "hybrid_nodeadm_commit": descriptor["hybrid_artifacts"]["nodeadm_commit"],
        "hybrid_nodeadm_sha256": approved_digest,
    }
    node_runner.verify_installation(
        contract, "/opt/superplane/node-runtime/hybrid_bootstrap_runner.py"
    )
    node_runner.verify_hybrid_runtime(contract)
    if node_runner.file_digest(binary) != approved_digest:
        raise ValueError("hybrid binary differs from approved build")
    tracker = node_runner.secure_path(node_runner.HYBRID_TRACKER_PATH)
    with tracker.open("rb") as source:
        content = source.read(4097)
    if not node_runner.valid_hybrid_tracker(content):
        raise ValueError("hybrid installation tracker unavailable")
    for unit in ("containerd.service", "amazon-ssm-agent.service"):
        result = checked(["systemctl", "show", unit, "--property=LoadState"])
        if result.returncode or result.stdout.strip() != "LoadState=loaded":
            raise ValueError("required service unit unavailable: " + unit)
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "invalid-node-config.yaml"
        config.write_text("unknown: true\n")
        result = checked(
            [str(binary), "init", "--config-source", config.as_uri()], timeout=35
        )
        if (
            result.returncode == 0
            or 'unknown field "unknown"' not in result.stderr + result.stdout
        ):
            raise ValueError("hybrid init did not reach strict config parsing")
    unit = "amazon-ssm-agent.service"
    restarted = checked(["systemctl", "restart", unit], timeout=35)
    if restarted.returncode:
        raise ValueError("isolated SSM agent did not survive restart")
    active = checked(["systemctl", "is-active", unit])
    process = checked(["systemctl", "show", unit, "--property=MainPID"])
    process_id = re.fullmatch(r"MainPID=([1-9][0-9]{0,8})", process.stdout.strip())
    if (
        active.returncode
        or active.stdout.strip() != "active"
        or process.returncode
        or process_id is None
    ):
        raise ValueError("isolated SSM agent did not survive restart")
    try:
        executable = os.readlink("/proc/" + process_id.group(1) + "/exe")
    except OSError:
        raise ValueError("isolated SSM agent process unavailable") from None
    if executable != "/usr/bin/amazon-ssm-agent":
        raise ValueError("isolated SSM agent process differs from installed binary")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nodeadm-sha256", required=True)
    parser.add_argument("--descriptor", type=Path, required=True)
    parser.add_argument("--descriptor-sha256", required=True)
    parser.add_argument(
        "--nodeadm-binary",
        type=Path,
        default=Path("/usr/bin/superplane-hybrid-nodeadm"),
    )
    options = parser.parse_args()
    check(
        options.nodeadm_binary,
        options.nodeadm_sha256,
        options.descriptor,
        options.descriptor_sha256,
    )


if __name__ == "__main__":
    main()
