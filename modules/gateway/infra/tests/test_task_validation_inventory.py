"""Exercise the real Terraform policy/bindings and both ConfigMap renderers offline."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

INFRA = Path(__file__).resolve().parents[1]
ROOT = INFRA.parents[2]
ACCOUNT = "123456789012"
TABLE = "example-validation-jobs"
TABLE_ARN = f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/{TABLE}"
BINDINGS = {
    "request_table_arn": f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/example-webhook-events",
    "authority_table_arn": f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/adp-example-agent-authority",
    "artifact_bucket_arn": "arn:aws:s3:::example-task-artifacts",
    "dynamodb_key_arn": f"arn:aws:kms:us-east-1:{ACCOUNT}:key/example",
    "region": "us-east-1",
    "account_id": ACCOUNT,
}


def preparation_policy(**kwargs):
    spec = importlib.util.spec_from_file_location("task_inventory_prepare", INFRA.parent / "scripts/prepare-task-api-deployment.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.render_policy(**BINDINGS, **kwargs)


@pytest.fixture
def terraform_source(tmp_path):
    if shutil.which("terraform") is None:
        pytest.skip("Terraform required")
    source = (INFRA / "task-api.tf").read_text()
    # Keep the actual variables, validation and locals; exclude AWS resources.
    blocks = re.findall(r"^(?:variable [^\n]+|locals) \{\n.*?^\}", source, re.MULTILINE | re.DOTALL)
    source = "\n\n".join(blocks)
    for ref, value in {
        "data.aws_partition.current.partition": '"aws"',
        "data.aws_caller_identity.current.account_id": f'"{ACCOUNT}"',
    }.items():
        source = source.replace("${" + ref + "}", value.strip('"')).replace(ref, value)
    source += """
variable "aws_region" { default = "us-east-1" }
variable "environment" { default = "example" }
locals {
  worker_events_table = "example-webhook-events"
  worker_events_key = "arn:aws:kms:us-east-1:123456789012:key/example"
}
output "policy" { value = local.task_api_policy }
output "config" { value = local.task_api_config }
output "retained_bindings" { value = var.task_api_runtime_bindings }
"""
    (tmp_path / "main.tf").write_text(source)
    shutil.copytree(INFRA / "policies", tmp_path / "policies")
    subprocess.run(["terraform", "init", "-backend=false", "-input=false"], cwd=tmp_path, check=True, capture_output=True)
    return tmp_path


def plan(source, table_name):
    bindings = {} if table_name is None else {"validation_table_name": table_name}
    (source / "terraform.tfvars.json").write_text(
        json.dumps({"task_api_runtime_bindings": bindings, "task_api_artifact_bucket_name": "example-task-artifacts"})
    )
    return subprocess.run(["terraform", "plan", "-input=false", "-out=review.tfplan", "-no-color"], cwd=source, capture_output=True, text=True)


@pytest.mark.parametrize("table_name", [None, "", TABLE])
def test_optional_inventory_keeps_existing_grants_and_rollout_gates(terraform_source, table_name):
    result = plan(terraform_source, table_name)
    assert result.returncode == 0, result.stderr
    outputs = json.loads(subprocess.check_output(["terraform", "show", "-json", "review.tfplan"], cwd=terraform_source))["planned_values"]["outputs"]
    policy = json.loads(outputs["policy"]["value"])
    assert policy == preparation_policy(validation_table_arn=TABLE_ARN if table_name else "")
    base = preparation_policy()
    assert policy["Statement"][: len(base["Statement"])] == base["Statement"]
    assert outputs["config"]["value"]["task-validation-table-name"] == (table_name or "")
    assert outputs["retained_bindings"]["value"]["validation_table_name"] == (table_name or "")
    for flag in ("admission", "read", "worker", "recovery"):
        assert outputs["config"]["value"][f"task-api-{flag}-enabled"] == "false"
    if table_name:
        # Recovery audits must fence the validation inventory in a condition-only
        # transaction. No mutations/Scan, indexes, foreign tables or non-Task/
        # missing partition keys can be authorized by this statement.
        assert policy["Statement"][len(base["Statement"]) :] == [
            {
                "Sid": "TaskValidationInventoryRead",
                "Effect": "Allow",
                "Action": ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:ConditionCheckItem"],
                "Resource": TABLE_ARN,
                "Condition": {
                    "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["TASK#*"]},
                    "Null": {"dynamodb:LeadingKeys": "false"},
                },
            }
        ]
    else:
        assert policy == base
    retained = (INFRA / "release-configuration.tf").read_text()
    assert re.search(r"task_api_runtime_bindings\s*=\s*var.task_api_runtime_bindings", retained)


@pytest.mark.parametrize("table_name", ["*", TABLE_ARN, TABLE + "/index/lookup", "bad\nname", "ab"])
def test_terraform_rejects_non_table_bindings(terraform_source, table_name):
    result = plan(terraform_source, table_name)
    assert result.returncode != 0
    assert "Task validation inventory requires one existing DynamoDB table name" in result.stderr


@pytest.mark.parametrize(
    "arn", [TABLE_ARN + "/index/lookup", TABLE_ARN + "*", TABLE_ARN.replace(ACCOUNT, "111111111111"), TABLE_ARN.replace("us-east-1", "us-west-2")]
)
def test_preparation_rejects_expanded_or_foreign_table_grants(arn):
    with pytest.raises(ValueError, match="one exact table"):
        preparation_policy(validation_table_arn=arn)


@pytest.mark.parametrize("renderer", [".github/workflows/gateway-deploy.yml", "platform/scripts/deploy-all.sh"])
@pytest.mark.parametrize("value", ["", TABLE, "bad|name", "bad\nname"])
def test_both_renderers_preserve_empty_binding_and_refuse_injection(renderer, value):
    source = (ROOT / renderer).read_text()
    block = re.search(r"^ +ADP_VALIDATION_TABLE=\$\(get_authority_ssm.*?^ +fi$", source, re.MULTILINE | re.DOTALL).group()
    assert '"/adp/${ENVIRONMENT}/gateway/task-validation-table-name" ""' in block
    expression = re.search(r'-e "(s\|__ADP_VALIDATION_TABLE__\|.*?\|g)"', source).group(1)
    config = yaml.safe_load((ROOT / "modules/gateway/k8s/configmap.yaml").read_text())
    template = config["data"]["ADP_VALIDATION_TABLE"]
    script = (
        """set -eu
get_authority_ssm() { printf '%s' "$FIXTURE_TABLE"; }
fail() { printf '%s' "$1" >&2; exit 1; }
"""
        + block
        + '\nsed "'
        + expression
        + '"'
    )
    result = subprocess.run(
        ["bash", "-c", script], input=template, text=True, capture_output=True, env={**os.environ, "ENVIRONMENT": "example", "FIXTURE_TABLE": value}
    )
    if "bad" in value:
        assert result.returncode != 0
        assert "Invalid Task validation inventory table name" in result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout == value
