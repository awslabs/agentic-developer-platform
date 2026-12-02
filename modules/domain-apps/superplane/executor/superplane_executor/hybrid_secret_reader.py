"""Retrieve an operation's activation code on its exact prepared EC2 instance."""

import re
import subprocess

if __package__ in {None, ""}:
    import node_runner as runner
    from hybrid_secret_contract import parameter_arn, parameter_name
else:
    from . import node_runner as runner
    from .hybrid_secret_contract import parameter_arn, parameter_name


def read_secret(contract):
    if contract.get("purpose") != "hybrid-bootstrap":
        raise runner.RunnerRefused("hybrid bootstrap contract required")
    name = parameter_name(
        contract["org_id"],
        contract["workspace_id"],
        contract["operation_id"],
        contract["allocation_id"],
        contract["instance_id"],
    )
    if contract.get("secret_parameter_name") != name:
        raise runner.RunnerRefused("original hybrid secret identity differs")
    try:
        artifact = runner.decode_json(runner.MANIFEST_PATH.read_bytes())
        files = artifact.get("files") if isinstance(artifact, dict) else None
        digest = files.get("/usr/bin/aws") if isinstance(files, dict) else None
        if not isinstance(digest, str) or not runner.HEX.fullmatch(digest):
            raise runner.RunnerRefused("prepared hybrid secret reader unavailable")
        if runner.file_digest("/usr/bin/aws") != digest:
            raise runner.RunnerRefused("installed hybrid secret reader differs")
        runner.verify_instance(contract)
        raw = runner.fixed_command(
            [
                "/usr/bin/aws",
                "ssm",
                "get-parameter",
                "--name",
                name,
                "--with-decryption",
                "--region",
                contract["cluster_region"],
                "--no-cli-pager",
                "--output",
                "json",
            ],
            timeout=8,
        )
        if len(raw) > 4096:
            raise runner.RunnerRefused("hybrid secret response exceeds bound")
        value = runner.decode_json(raw)
        secret = value["Parameter"]
        if (
            secret.get("Name") != name
            or secret.get("ARN") != parameter_arn(contract)
            or secret.get("Type") != "SecureString"
            or type(secret.get("Version")) is not int
            or secret["Version"] != 1
            or not isinstance(secret.get("Value"), str)
            or not re.fullmatch(r"[A-Za-z0-9+=/._-]{20,250}", secret["Value"])
        ):
            raise runner.RunnerRefused("original hybrid secret identity differs")
        runner.verify_instance(contract)
        return secret["Value"]
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
    ):
        raise runner.RunnerRefused("original hybrid secret unavailable") from None
