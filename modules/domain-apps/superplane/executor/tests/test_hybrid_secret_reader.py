"""Protected hybrid activation retrieval never puts secret bytes in command state."""

import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from superplane_executor import (
    hybrid_bootstrap_runner,
    hybrid_secret_reader,
    node_runner,
)
from superplane_executor.hybrid_secret_contract import parameter_arn, parameter_name
from superplane_executor.node_command_plan import DOCUMENTS, validate
from test_hybrid_role_preflight import descriptor
from test_node_runners import contract

CODE = "FixtureActivationCode0123456789"
ACTIVATION = "12345678-1234-1234-1234-123456789abc"
INSTALLED_TRACKER = (
    "Artifacts:\n"
    "  CniPlugins: true\n"
    "  Containerd: none\n"
    "  IamAuthenticator: true\n"
    "  IamRolesAnywhere: false\n"
    "  ImageCredentialProvider: true\n"
    "  Iptables: true\n"
    "  Kubectl: true\n"
    "  Kubelet: true\n"
    "  Ssm: true\n"
)


def hybrid_contract():
    selected = contract()
    selected["purpose"] = "hybrid-bootstrap"
    selected["cluster_region"] = "us-west-2"
    selected["cluster_arn"] = selected["cluster_arn"].replace("us-east-1", "us-west-2")
    selected["node_config"]["spec"]["kubelet"]["flags"][0] += (
        ",topology.kubernetes.io/region=us-east-1,topology.kubernetes.io/zone=us-east-1a"
    )
    selected["activation_id"] = ACTIVATION
    selected["hybrid_nodeadm_commit"] = node_runner.HYBRID_NODEADM_COMMIT
    selected["hybrid_nodeadm_sha256"] = "f" * 64
    selected["hybrid_role_arn"] = (
        f"arn:aws:iam::{selected['account_id']}:role/hybrid-node"
    )
    selected["hybrid_role_id"] = "AROA" + "A" * 16
    selected["secret_parameter_name"] = parameter_name(
        *(
            selected[field]
            for field in (
                "org_id",
                "workspace_id",
                "operation_id",
                "allocation_id",
                "instance_id",
            )
        )
    )
    return selected


@pytest.mark.parametrize("change", ["missing", "region", "zone"])
def test_hybrid_config_requires_original_compute_topology(change):
    selected = hybrid_contract()
    flags = selected["node_config"]["spec"]["kubelet"]["flags"]
    if change == "missing":
        flags[0] = flags[0].split(",topology.", 1)[0]
    elif change == "region":
        flags[0] = flags[0].replace("region=us-east-1", "region=us-west-2")
    else:
        flags[0] = flags[0].replace("zone=us-east-1a", "zone=us-east-1b")
    with pytest.raises(node_runner.RunnerRefused, match="ownership flags"):
        node_runner.validate_node_config(selected["node_config"], selected)


def test_hybrid_installer_descriptor_pins_secret_key_wrapper_and_document():
    approved = descriptor()
    approved["hybrid"].update(
        wrapper_sha256="e" * 64,
        secret_key_arn="arn:aws:kms:us-west-2:000000000002:key/12345678-1234-1234-1234-123456789abc",
        nodeadm_commit=node_runner.HYBRID_NODEADM_COMMIT,
        nodeadm_sha256="f" * 64,
    )
    assert validate(approved) == approved
    approved["hybrid"]["nodeadm_commit"] = node_runner.NODEADM_COMMIT
    with pytest.raises(ValueError, match="hybrid binary"):
        validate(approved)
    approved["hybrid"]["nodeadm_commit"] = node_runner.HYBRID_NODEADM_COMMIT
    approved["hybrid"]["secret_key_arn"] = "arn:aws:kms:*"
    with pytest.raises(ValueError, match="hybrid secret"):
        validate(approved)
    source = (
        Path(__file__).resolve().parents[1]
        / "node-command/hybrid-bootstrap-document-v2.json"
    ).read_bytes()
    assert hashlib.sha256(source).hexdigest() == DOCUMENTS["hybrid-bootstrap"][1]
    assert "{{ Contract }}" in source.decode()
    assert CODE not in source.decode()
    document = json.loads(source)
    shell = document["mainSteps"][0]["inputs"]["runCommand"]
    assert len(shell) == 1
    assert shell[0].startswith("exec /usr/bin/systemd-run --no-block ")
    assert "--unit=superplane-hybrid-bootstrap" in shell[0]
    assert "--property=RuntimeMaxSec=330" in shell[0]
    assert "hybrid-bootstrap-v1 '{{ Contract }}'" in shell[0]
    assert "/usr/bin/systemd-run" in node_runner.HYBRID_FILES
    assert {
        node_runner.HYBRID_TRACKER_PATH,
        "/etc/amazon/ssm/amazon-ssm-agent.json",
        "/opt/ssm/ssm-setup-cli",
        "/usr/bin/amazon-ssm-agent",
        "/etc/eks/image-credential-provider/ecr-credential-provider",
        "/etc/systemd/system/kubelet.service",
        "/usr/local/bin/aws-iam-authenticator",
        "/usr/local/bin/kubectl",
    } <= node_runner.HYBRID_FILES


def test_remote_contract_is_bound_to_different_approved_cluster_region():
    selected = hybrid_contract()
    encoded = base64.b64encode(node_runner.canonical(selected).encode()).decode()
    assert node_runner.decode_contract(encoded, "hybrid-bootstrap") == selected
    selected["cluster_region"] = selected["region"]
    with pytest.raises(node_runner.RunnerRefused):
        node_runner.decode_contract(
            base64.b64encode(node_runner.canonical(selected).encode()).decode(),
            "hybrid-bootstrap",
        )


@pytest.mark.parametrize("tamper", ["region", "activation", "secret-ref"])
def test_hybrid_contract_cannot_choose_cluster_or_secret(tamper):
    selected = hybrid_contract()
    if tamper == "region":
        selected["cluster_region"] = "eu-west-1"
    elif tamper == "activation":
        selected["activation_id"] = "unexpected"
    else:
        selected["secret_parameter_name"] += "-other"
    with pytest.raises(node_runner.RunnerRefused):
        node_runner.decode_contract(
            base64.b64encode(node_runner.canonical(selected).encode()).decode(),
            "hybrid-bootstrap",
        )


@pytest.mark.parametrize(
    "tamper",
    [
        "wrong-name",
        "wrong-arn",
        "plaintext",
        "later-version",
        "bad-code",
        "short-code",
        "long-code",
        "oversize",
    ],
)
def test_prepared_node_reads_only_exact_secure_parameter(monkeypatch, tamper):
    selected = hybrid_contract()
    descriptor = {
        "files": {"/usr/bin/aws": "a" * 64},
    }
    monkeypatch.setattr(
        node_runner,
        "MANIFEST_PATH",
        SimpleNamespace(read_bytes=lambda: node_runner.canonical(descriptor).encode()),
    )
    monkeypatch.setattr(node_runner, "file_digest", lambda _: "a" * 64)
    verify = Mock()
    monkeypatch.setattr(node_runner, "verify_instance", verify)
    parameter = {
        "Name": selected["secret_parameter_name"],
        "ARN": parameter_arn(selected),
        "Type": "SecureString",
        "Version": 1,
        "Value": CODE,
    }
    if tamper == "wrong-name":
        parameter["Name"] += "-other"
    elif tamper == "wrong-arn":
        parameter["ARN"] = parameter["ARN"].replace("us-west-2", "us-east-1")
    elif tamper == "plaintext":
        parameter["Type"] = "String"
    elif tamper == "later-version":
        parameter["Version"] = 2
    elif tamper == "bad-code":
        parameter["Value"] = "secret with spaces"
    elif tamper == "short-code":
        parameter["Value"] = "x" * 19
    elif tamper == "long-code":
        parameter["Value"] = "x" * 251
    elif tamper == "oversize":
        parameter["Value"] = "x" * 5000
    arguments = []

    def command(value, *, timeout):
        arguments.extend(value)
        assert timeout == 8
        return json.dumps({"Parameter": parameter})

    monkeypatch.setattr(node_runner, "fixed_command", command)
    with pytest.raises(node_runner.RunnerRefused) as error:
        hybrid_secret_reader.read_secret(selected)
    assert CODE not in str(error.value)
    assert CODE not in " ".join(arguments)
    assert arguments == [
        "/usr/bin/aws",
        "ssm",
        "get-parameter",
        "--name",
        selected["secret_parameter_name"],
        "--with-decryption",
        "--region",
        "us-west-2",
        "--no-cli-pager",
        "--output",
        "json",
    ]
    assert verify.call_count == 1


@pytest.mark.parametrize("code", [CODE, "A" * 20, "A" * 250])
def test_prepared_node_success_never_exposes_code_in_command(monkeypatch, code):
    selected = hybrid_contract()
    monkeypatch.setattr(
        node_runner,
        "MANIFEST_PATH",
        SimpleNamespace(
            read_bytes=lambda: b'{"files":{"/usr/bin/aws":"' + b"a" * 64 + b'"}}'
        ),
    )
    monkeypatch.setattr(node_runner, "file_digest", lambda _: "a" * 64)
    verify = Mock()
    monkeypatch.setattr(node_runner, "verify_instance", verify)
    call = Mock(
        return_value=json.dumps(
            {
                "Parameter": {
                    "Name": selected["secret_parameter_name"],
                    "ARN": parameter_arn(selected),
                    "Type": "SecureString",
                    "Version": 1,
                    "Value": code,
                }
            }
        )
    )
    monkeypatch.setattr(node_runner, "fixed_command", call)
    assert hybrid_secret_reader.read_secret(selected) == code
    assert code not in str(call.call_args)
    assert verify.call_count == 2


def test_missing_or_replaced_prepared_reader_refuses_before_secret_read(monkeypatch):
    selected = hybrid_contract()
    monkeypatch.setattr(
        node_runner,
        "MANIFEST_PATH",
        SimpleNamespace(read_bytes=lambda: b'{"files":{}}'),
    )
    invoked = Mock()
    monkeypatch.setattr(node_runner, "fixed_command", invoked)
    with pytest.raises(node_runner.RunnerRefused):
        hybrid_secret_reader.read_secret(selected)
    invoked.assert_not_called()


@pytest.mark.parametrize("claim_hybrid_commit", [False, True])
def test_unverified_runtime_never_enters_hybrid_bootstrap(
    monkeypatch, claim_hybrid_commit
):
    selected = hybrid_contract()
    if claim_hybrid_commit:
        selected["runtime_manifest"]["nodeadm_commit"] = (
            node_runner.HYBRID_NODEADM_COMMIT
        )
    monkeypatch.setattr(node_runner, "verify_installation", Mock())
    monkeypatch.setattr(node_runner, "file_digest", lambda _: "e" * 64)
    secret = Mock()
    command = Mock()
    monkeypatch.setattr(hybrid_secret_reader, "read_secret", secret)
    monkeypatch.setattr(hybrid_bootstrap_runner.subprocess, "run", command)
    with pytest.raises(node_runner.RunnerRefused, match="nodeadm"):
        hybrid_bootstrap_runner.execute(selected)
    secret.assert_not_called()
    command.assert_not_called()


@pytest.mark.parametrize("digest", ["e" * 64, "f" * 64])
def test_hybrid_binary_must_match_approved_distinct_artifact(
    monkeypatch, tmp_path, digest
):
    selected = hybrid_contract()
    tracker = tmp_path / "tracker"
    tracker.write_text(INSTALLED_TRACKER)
    monkeypatch.setattr(node_runner, "HYBRID_TRACKER_PATH", str(tracker))
    monkeypatch.setattr(node_runner, "secure_path", Path)
    monkeypatch.setattr(node_runner, "file_digest", lambda path: digest)
    assert node_runner.HYBRID_NODEADM_PATH != "/usr/bin/nodeadm"
    if digest != selected["hybrid_nodeadm_sha256"]:
        with pytest.raises(node_runner.RunnerRefused, match="hybrid nodeadm"):
            node_runner.verify_hybrid_runtime(selected)
    else:
        node_runner.verify_hybrid_runtime(selected)


@pytest.mark.parametrize(
    "tracker_content",
    [
        None,
        "",
        "x" * 65537,
        "artifacts: {}\n",
        INSTALLED_TRACKER.replace("  Kubelet: true", "  Kubelet: false"),
        INSTALLED_TRACKER + "unreviewed: true\n",
    ],
)
def test_missing_hybrid_installation_refuses_before_secret_or_init(
    monkeypatch, tmp_path, tracker_content
):
    selected = hybrid_contract()
    tracker = tmp_path / "tracker"
    if tracker_content is not None:
        tracker.write_text(tracker_content)
    monkeypatch.setattr(node_runner, "HYBRID_TRACKER_PATH", str(tracker))
    monkeypatch.setattr(node_runner, "secure_path", Path)
    monkeypatch.setattr(node_runner, "file_digest", lambda path: "f" * 64)
    monkeypatch.setattr(node_runner, "verify_installation", Mock())
    secret = Mock()
    command = Mock()
    monkeypatch.setattr(hybrid_secret_reader, "read_secret", secret)
    monkeypatch.setattr(hybrid_bootstrap_runner.subprocess, "run", command)
    with pytest.raises(node_runner.RunnerRefused, match="installed hybrid components"):
        hybrid_bootstrap_runner.execute(selected)
    secret.assert_not_called()
    command.assert_not_called()


def test_hybrid_command_uses_bootstrap_deadline_not_probe_deadline(monkeypatch):
    monkeypatch.setattr(node_runner, "PROBE_LIMIT", 0)
    monkeypatch.setattr(node_runner, "BOOTSTRAP_LIMIT", 1)
    assert node_runner.bounded_execution(lambda _: None, hybrid_contract()) is None


def test_hybrid_bootstrap_consumes_secret_only_from_memory(monkeypatch):
    selected = hybrid_contract()
    monkeypatch.setattr(node_runner, "verify_installation", Mock())
    monkeypatch.setattr(node_runner, "verify_hybrid_runtime", Mock())
    monkeypatch.setattr(node_runner, "verify_native_runtime", Mock())
    monkeypatch.setattr(node_runner, "verify_instance", Mock())
    monkeypatch.setattr(hybrid_bootstrap_runner, "require_fresh_credentials", Mock())
    identity = Mock()
    monkeypatch.setattr(hybrid_bootstrap_runner, "verify_ssm_identity", identity)
    monkeypatch.setattr(
        hybrid_bootstrap_runner.native, "verify_bootstrap_exclusive", Mock()
    )
    latch = Mock()
    monkeypatch.setattr(hybrid_bootstrap_runner.native, "latch_init", latch)
    monkeypatch.setattr(hybrid_secret_reader, "read_secret", Mock(return_value=CODE))
    captured = {}

    def init(arguments, **options):
        descriptor = options["pass_fds"][0]
        captured["descriptor"] = descriptor
        captured["config"] = json.loads(os.read(descriptor, 8192))
        captured["arguments"] = arguments
        captured["options"] = options

    monkeypatch.setattr(hybrid_bootstrap_runner.subprocess, "run", init)
    result = hybrid_bootstrap_runner.execute(selected)
    assert result == node_runner.success_receipt(selected)
    assert CODE not in json.dumps(result)
    assert captured["config"]["spec"]["hybrid"]["ssm"] == {
        "activationCode": CODE,
        "activationId": ACTIVATION,
    }
    assert captured["config"]["spec"]["cluster"]["region"] == "us-west-2"
    assert captured["config"]["spec"]["kubelet"]["flags"][0].endswith(
        ",topology.kubernetes.io/region=us-east-1,topology.kubernetes.io/zone=us-east-1a"
    )
    assert captured["arguments"][0] == node_runner.HYBRID_NODEADM_PATH
    assert (
        captured["options"]["env"]["AWS_SHARED_CREDENTIALS_FILE"]
        == "/root/.aws/credentials"
    )
    assert captured["options"]["env"]["AWS_CONFIG_FILE"] == "/dev/null"
    assert captured["options"]["env"]["AWS_EC2_METADATA_DISABLED"] == "true"
    assert node_runner.clean_environment()["AWS_SHARED_CREDENTIALS_FILE"] == "/dev/null"
    identity.assert_called_once_with(selected)
    assert CODE not in json.dumps(captured["arguments"])
    assert CODE not in json.dumps(captured["options"], default=str)
    assert (
        captured["options"]["stdout"]
        == captured["options"]["stderr"]
        == subprocess.DEVNULL
    )
    latch.assert_called_once_with(selected)
    with pytest.raises(OSError):
        os.read(captured["descriptor"], 1)


def test_missing_hybrid_secret_never_starts_nodeadm(monkeypatch):
    selected = hybrid_contract()
    monkeypatch.setattr(node_runner, "verify_installation", Mock())
    monkeypatch.setattr(node_runner, "verify_hybrid_runtime", Mock())
    monkeypatch.setattr(node_runner, "verify_native_runtime", Mock())
    monkeypatch.setattr(node_runner, "verify_instance", Mock())
    monkeypatch.setattr(hybrid_bootstrap_runner, "require_fresh_credentials", Mock())
    monkeypatch.setattr(
        hybrid_bootstrap_runner.native, "verify_bootstrap_exclusive", Mock()
    )
    latch = Mock()
    init = Mock()
    monkeypatch.setattr(hybrid_bootstrap_runner.native, "latch_init", latch)
    monkeypatch.setattr(hybrid_bootstrap_runner.subprocess, "run", init)
    monkeypatch.setattr(
        hybrid_secret_reader,
        "read_secret",
        Mock(side_effect=node_runner.RunnerRefused("secret missing")),
    )
    with pytest.raises(node_runner.RunnerRefused):
        hybrid_bootstrap_runner.execute(selected)
    latch.assert_not_called()
    init.assert_not_called()


@pytest.mark.parametrize(
    "fault", [None, "account", "role", "role_id", "managed_id", "region", "permissions"]
)
def test_generated_ssm_credentials_must_identify_exact_approved_role(
    monkeypatch, tmp_path, fault
):
    selected = hybrid_contract()
    managed = "mi-" + "a" * 17
    credentials = tmp_path / "credentials"
    credentials.write_text("fixture generated credentials")
    credentials.chmod(0o644 if fault == "permissions" else 0o600)
    registration = tmp_path / "registration"
    registration.write_text(
        json.dumps(
            {
                "ManagedInstanceID": managed
                if fault != "managed_id"
                else "i-" + "a" * 17,
                "Region": "other" if fault == "region" else selected["cluster_region"],
            }
        )
    )
    monkeypatch.setattr(hybrid_bootstrap_runner, "SSM_CREDENTIALS", credentials)
    monkeypatch.setattr(hybrid_bootstrap_runner, "SSM_REGISTRATION", registration)
    monkeypatch.setattr(node_runner, "secure_path", lambda path, **kwargs: path)
    identity = {
        "Account": selected["account_id"],
        "Arn": f"arn:aws:sts::{selected['account_id']}:assumed-role/hybrid-node/{managed}",
        "UserId": f"{selected['hybrid_role_id']}:{managed}",
    }
    if fault in {"account", "role", "role_id"}:
        identity[{"account": "Account", "role": "Arn", "role_id": "UserId"}[fault]] = (
            "foreign"
        )
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient-human-key")
    monkeypatch.setenv("AWS_PROFILE", "ambient-human-profile")

    def command(arguments, **options):
        assert arguments[:3] == ["/usr/bin/aws", "sts", "get-caller-identity"]
        assert "AWS_ACCESS_KEY_ID" not in options["env"]
        assert options["env"]["AWS_PROFILE"] == "default"
        assert options["env"]["AWS_SHARED_CREDENTIALS_FILE"] == str(credentials)
        assert options["env"]["AWS_EC2_METADATA_DISABLED"] == "true"
        return SimpleNamespace(stdout=json.dumps(identity).encode())

    monkeypatch.setattr(hybrid_bootstrap_runner.subprocess, "run", command)
    if fault:
        with pytest.raises(node_runner.RunnerRefused):
            hybrid_bootstrap_runner.verify_ssm_identity(selected)
    else:
        hybrid_bootstrap_runner.verify_ssm_identity(selected)
    with pytest.raises(node_runner.RunnerRefused, match="preexisting"):
        hybrid_bootstrap_runner.require_fresh_credentials()
