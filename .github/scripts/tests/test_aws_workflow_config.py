import importlib.util
import json
from pathlib import Path
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "aws_workflow_config", ROOT / ".github/scripts/aws_workflow_config.py"
)
config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(config)

TARGET = dict(
    profile="superplane-deploy",
    environment="dev",
    region="us-east-1",
    account="123456789012",
    repository="example/platform",
)


def document():
    return dict(
        schema_version=1,
        profile=TARGET["profile"],
        environment="dev",
        region="us-east-1",
        account_id=TARGET["account"],
        repository=TARGET["repository"],
        role_arn=config.target(
            "superplane-deploy", "dev", "us-east-1", TARGET["account"]
        )[0],
        values={"SUPERPLANE_DEV_INSTALL_ENV_S3_URI": "s3://example/environment.yaml"},
    )


def test_same_target_configuration_preserves_existing_role():
    values = config.validate(document(), **TARGET)
    assert values["ADP_DEPLOY_ROLE_ARN"] == document()["role_arn"]
    assert values["ADP_ACCOUNT_ID"] == TARGET["account"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("account_id", "999999999999"),
        ("repository", "other/repo"),
        ("region", "eu-west-1"),
        ("role_arn", "arn:aws:iam::123456789012:role/admin"),
        ("environment", "prod"),
    ],
)
def test_wrong_target_refused(key, value):
    data = document()
    data[key] = value
    with pytest.raises(ValueError):
        config.validate(data, **TARGET)


@pytest.mark.parametrize(
    "values",
    [
        {"AWS_ACCESS_KEY_ID": "key"},
        {"ADP_ASSISTANT_APPROVED_TARGET": "yes"},
        {"SUPERPLANE_DEV_INSTALL_ENV_S3_URI": "value\nAWS_ROLE_ARN=admin"},
    ],
)
def test_credentials_approval_and_env_injection_refused(values):
    data = document()
    data["values"] = values
    with pytest.raises(ValueError):
        config.validate(data, **TARGET)


def test_bootstrap_uses_sts_metadata_only(monkeypatch, tmp_path):
    calls = []

    def aws(region, *args):
        calls.append(args)
        return {
            "Account": TARGET["account"],
            "Arn": "arn:aws:sts::123456789012:assumed-role/runner/job",
        }

    monkeypatch.setattr(config, "aws", aws)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "config",
            "bootstrap",
            "--profile",
            "superplane-deploy",
            "--environment",
            "dev",
            "--region",
            "us-east-1",
        ],
    )
    config.main()
    assert calls == [("sts", "get-caller-identity")]
    assert document()["role_arn"] in (tmp_path / "output").read_text()


def test_read_requires_trusted_role_before_ssm(monkeypatch):
    calls = []

    def aws(region, *args):
        calls.append(args)
        return {
            "Account": TARGET["account"],
            "Arn": "arn:aws:sts::123456789012:assumed-role/runner/job",
        }

    monkeypatch.setattr(config, "aws", aws)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "config",
            "read",
            "--profile",
            "superplane-deploy",
            "--environment",
            "dev",
            "--region",
            "us-east-1",
        ],
    )
    with pytest.raises(ValueError, match="trusted OIDC role"):
        config.main()
    assert calls == [("sts", "get-caller-identity")]


def test_signed_role_read_exports_only_validated_settings(monkeypatch, tmp_path):
    def aws(region, *args):
        if args == ("sts", "get-caller-identity"):
            return {
                "Account": TARGET["account"],
                "Arn": "arn:aws:sts::123456789012:assumed-role/adp-dev-skypilot-trusted-deployment/job",
            }
        assert args == (
            "ssm",
            "get-parameter",
            "--name",
            "/adp/dev/superplane/workflow-config/superplane-deploy",
        )
        return {
            "Parameter": {
                "Type": "String",
                "Version": 1,
                "Value": json.dumps(document()),
            }
        }

    monkeypatch.setattr(config, "aws", aws)
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "env"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_REPOSITORY", TARGET["repository"])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "config",
            "read",
            "--profile",
            "superplane-deploy",
            "--environment",
            "dev",
            "--region",
            "us-east-1",
        ],
    )
    config.main()
    assert (
        "SUPERPLANE_DEV_INSTALL_ENV_S3_URI=s3://example/environment.yaml\n"
        in (tmp_path / "env").read_text()
    )


def test_superplane_workflows_no_longer_read_github_variables():
    for path in (ROOT / ".github/workflows").glob("superplane-*.yml"):
        text = path.read_text()
        assert "vars." not in text, path
        parsed = yaml.safe_load(text)
        for job in parsed["jobs"].values():
            for step in job.get("steps", []):
                if step.get("uses") == "./.github/actions/aws-workflow-config":
                    assert job["permissions"]["id-token"] == "write"
                    assert "environment" in job
    action = (ROOT / ".github/actions/aws-workflow-config/action.yml").read_text()
    assert "./.github/actions/trusted-deployment" in action
    assert "./.github/actions/trusted-build" in action
    assert "./.github/actions/trusted-checks" in action
