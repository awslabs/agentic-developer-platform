"""Pinned hybrid SSM/nodeadm bootstrap with a single original-instance latch."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, "/opt/superplane/node-runtime")
    import hybrid_secret_reader
    import node_bootstrap_runner as native
    import node_runner as runner
else:
    from . import hybrid_secret_reader
    from . import node_bootstrap_runner as native
    from . import node_runner as runner


SSM_CREDENTIALS = Path("/root/.aws/credentials")
SSM_REGISTRATION = Path("/var/lib/amazon/ssm/registration")


def hybrid_environment():
    return {
        **runner.clean_environment(),
        "HOME": "/root",
        "AWS_PROFILE": "default",
        "AWS_SHARED_CREDENTIALS_FILE": str(SSM_CREDENTIALS),
        "AWS_EC2_METADATA_DISABLED": "true",
    }


def require_fresh_credentials():
    runner.secure_path(SSM_CREDENTIALS.parent.parent, directory=True)
    if SSM_CREDENTIALS.parent.exists() or SSM_CREDENTIALS.parent.is_symlink():
        runner.secure_path(SSM_CREDENTIALS.parent, directory=True)
    if os.path.lexists(SSM_CREDENTIALS):
        raise runner.RunnerRefused("preexisting shared AWS credentials refused")


def verify_ssm_identity(contract):
    credentials = runner.secure_path(SSM_CREDENTIALS)
    if credentials.stat().st_mode & 0o077:
        raise runner.RunnerRefused("SSM credentials must remain private")
    registration = runner.decode_json(runner.secure_path(SSM_REGISTRATION).read_bytes())
    managed_id = registration.get("ManagedInstanceID", "")
    if (
        not re.fullmatch(r"mi-[0-9a-f]{17}", managed_id)
        or registration.get("Region") != contract["cluster_region"]
    ):
        raise runner.RunnerRefused("SSM registered identity differs")
    response = subprocess.run(
        [
            "/usr/bin/aws",
            "sts",
            "get-caller-identity",
            "--region",
            contract["cluster_region"],
            "--output",
            "json",
            "--no-cli-pager",
        ],
        check=True,
        timeout=8,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=hybrid_environment(),
    )
    identity = runner.decode_json(response.stdout)
    role_name = contract["hybrid_role_arn"].rsplit("/", 1)[-1]
    if (
        identity.get("Account") != contract["account_id"]
        or identity.get("Arn")
        != f"arn:aws:sts::{contract['account_id']}:assumed-role/{role_name}/{managed_id}"
        or identity.get("UserId") != f"{contract['hybrid_role_id']}:{managed_id}"
    ):
        raise runner.RunnerRefused(
            "SSM credentials do not identify the approved hybrid role"
        )


def execute(contract):
    runner.verify_installation(contract, __file__)
    runner.verify_hybrid_runtime(contract)
    runner.verify_native_runtime(contract)
    runner.validate_node_config(contract["node_config"], contract)
    runner.verify_instance(contract)
    native.verify_bootstrap_exclusive()
    require_fresh_credentials()
    code = hybrid_secret_reader.read_secret(contract)
    runner.verify_instance(contract)
    if runner.deadline(contract) - time.time() < 300:
        raise runner.RunnerRefused("original hybrid deadline cannot contain bootstrap")
    native.latch_init(contract)
    config = json.loads(runner.canonical(contract["node_config"]))
    config["spec"]["cluster"]["region"] = contract["cluster_region"]
    config["spec"]["hybrid"] = {
        "ssm": {
            "activationId": contract["activation_id"],
            "activationCode": code,
        }
    }
    descriptor = os.memfd_create("superplane-hybrid-bootstrap", os.MFD_CLOEXEC)
    try:
        os.write(descriptor, runner.canonical(config).encode())
        os.lseek(descriptor, 0, os.SEEK_SET)
        remaining = min(runner.BOOTSTRAP_LIMIT, runner.deadline(contract) - time.time())
        if remaining <= 0:
            raise runner.RunnerRefused("original hybrid deadline expired after latch")
        subprocess.run(
            [
                runner.HYBRID_NODEADM_PATH,
                "init",
                "--config-source",
                f"file:///proc/self/fd/{descriptor}",
            ],
            check=True,
            timeout=remaining,
            pass_fds=(descriptor,),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=hybrid_environment(),
        )
    finally:
        os.close(descriptor)
    runner.verify_instance(contract)
    verify_ssm_identity(contract)
    return runner.success_receipt(contract)


def main(argv=None):
    return runner.entrypoint(
        "hybrid-bootstrap", execute, sys.argv[1:] if argv is None else argv
    )


if __name__ == "__main__":
    raise SystemExit(main())
