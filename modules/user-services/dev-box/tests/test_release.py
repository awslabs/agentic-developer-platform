"""Fixture-only release validation; no AWS mutation or credentials required."""

import importlib.util
import json
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "release.py"
SPEC = importlib.util.spec_from_file_location("dev_box_release", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


@pytest.fixture
def dispatch():
    return {
        "adp_correlation": "c" * 64,
        "adp_source_revision": "a" * 40,
        "adp_definition_revision": "b" * 40,
        "customer_aws_label": "selected-example",
        "customer_account_id": "000000000000",
        "environment": "dev",
        "region": "us-east-1",
        "image_id": "ami-0123456789abcdef0",
        "image_revision": "base-v1",
        "template_revision": "example-r1",
        "instance_size": "t3.small",
        "workspace_disk_gb": 40,
        "allowed_sizes": ["t3.small"],
        "max_disk_gb": 64,
        "infra_sha256": "d" * 64,
        "module_sha256": "e" * 64,
        "private_subnet_id": "subnet-0123456789abcdef0",
        "gateway_security_group_id": "sg-11111111111111111",
        "ssm_endpoint_security_group_id": "sg-22222222222222222",
        "controller_principal_arn": "arn:aws:iam::000000000000:role/example-controller",
        "deployment_id": "example-deployment",
        "kms_key_arn": "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000000",
        "dashboard_enabled": False,
    }


def test_release_manifest_is_deterministic_and_excludes_connection_label(dispatch):
    manifest = MODULE.create_manifest(dispatch, "a" * 40, "b" * 40)
    assert manifest == MODULE.create_manifest(dispatch, "a" * 40, "b" * 40)
    assert manifest["image_id"] == dispatch["image_id"]
    assert manifest["source_revision"] == dispatch["adp_source_revision"]
    assert manifest["controller_status"] == "absent"
    assert dispatch["customer_aws_label"] not in json.dumps(manifest)
    assert len(manifest["manifest_sha256"]) == 64


@pytest.mark.parametrize("field,value", [
    ("adp_source_revision", "f" * 40),
    ("adp_definition_revision", "f" * 40),
    ("adp_correlation", "missing"),
    ("customer_aws_label", ""),
    ("customer_account_id", ""),
    ("workspace_disk_gb", 20000),
    ("allowed_sizes", ["t3.medium"]),
    ("max_disk_gb", 20),
    ("image_id", "latest"),
])
def test_invalid_dispatch_rejected_before_release(dispatch, field, value):
    dispatch[field] = value
    with pytest.raises(ValueError):
        MODULE.create_manifest(dispatch, "a" * 40, "b" * 40)


def test_cli_uses_selected_connection_without_publishing_its_label(dispatch, tmp_path):
    import os
    import subprocess
    import sys

    output = tmp_path / "release.json"
    environment = dict(os.environ)
    environment.update({"DEV_BOX_" + key.upper(): json.dumps(value) if isinstance(value, (list, bool)) else str(value) for key, value in dispatch.items()})
    result = subprocess.run(
        [sys.executable, str(MODULE_PATH), "--from-env", "--actual-source", "a" * 40,
         "--actual-definition", "b" * 40, "--output", str(output)],
        check=False, env=environment, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    manifest = json.loads(output.read_text())
    assert manifest == MODULE.create_manifest(dispatch, "a" * 40, "b" * 40)
    assert dispatch["customer_aws_label"] not in output.read_text()


def test_missing_connection_rejected_without_creating_release(dispatch, tmp_path):
    import subprocess
    import sys

    dispatch["customer_aws_label"] = ""
    fixture = tmp_path / "dispatch.json"
    fixture.write_text(json.dumps(dispatch))
    output = tmp_path / "release.json"
    result = subprocess.run(
        [sys.executable, str(MODULE_PATH), "--dispatch", str(fixture),
         "--actual-source", "a" * 40, "--actual-definition", "b" * 40,
         "--output", str(output)], check=False, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "invalid selected connection" in result.stderr
    assert not output.exists()
