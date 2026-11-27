"""Evaluate the real Door output through Terraform's partial import graph.

The builtin provider stands in for IAM so these are real sequential imports,
with no credentials or cloud resources. Only the resource type/attribute is
substituted; Terraform evaluates the canonical output expression unchanged.
CI pins Terraform 1.14.6 in agent-context-ci.yml.
"""
import json
import os
from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[4]
INFRA = ROOT / "modules/agent-context/worker-door/infra"
IMAGE = "fixture.invalid/door@sha256:" + "a" * 64
ROLE_IDS = {name: f"arn:aws:iam::123456789012:role/adp-test-worker-door-{name}"
            for name in ("bootstrap", "runtime")}


@pytest.fixture
def terraform(tmp_path):
    source = (INFRA / "main.tf").read_text()
    output = re.search(r'(?ms)^output "configuration" \{\n.*?^\}', source).group()
    reference = 'aws_iam_role.door["runtime"].arn'
    assert output.count(reference) == 1
    output = output.replace(reference, 'terraform_data.role["runtime"].id')
    (tmp_path / "main.tf").write_text('''
resource "terraform_data" "role" {
  for_each = toset(["bootstrap", "runtime"])
}
resource "terraform_data" "policy" {
  for_each = toset(["bootstrap", "runtime"])
  input    = terraform_data.role[each.key].id
}
locals {
  bucket   = "owned-fixture-bucket"
  database = "owned_fixture_database"
}
variable "image" { type = string }
''' + output + "\n")
    (tmp_path / "terraform.tfvars.json").write_text(json.dumps({"image": IMAGE}))
    config = tmp_path / "terraform.rc"
    config.write_text("disable_checkpoint = true\n")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("AWS_", "TF_"))}
    env.update(AWS_EC2_METADATA_DISABLED="true", TF_IN_AUTOMATION="1",
               TF_CLI_CONFIG_FILE=str(config), CHECKPOINT_DISABLE="1")

    def run(*args):
        result = subprocess.run(["terraform", *args], cwd=tmp_path, env=env,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    run("init", "-backend=false", "-input=false", "-no-color")
    return run


@pytest.mark.parametrize("sequence", [
    (("role", "bootstrap"),),
    (("role", "runtime"),),
    (("policy", "bootstrap"),),
    (("policy", "runtime"),),
    (("role", "bootstrap"), ("role", "runtime"), ("policy", "bootstrap"), ("policy", "runtime")),
    (("role", "runtime"), ("role", "bootstrap"), ("policy", "runtime"), ("policy", "bootstrap")),
])
def test_partial_import_preserves_exact_state_and_runtime_output(terraform, sequence):
    imported = {}
    lineage = None
    serial = 0
    for kind, name in sequence:
        address = f'terraform_data.{kind}["{name}"]'
        identifier = ROLE_IDS[name] if kind == "role" else f"owned-{name}-policy"
        terraform("import", "-input=false", "-no-color", address, identifier)
        imported[address] = identifier
        state = json.loads(terraform("state", "pull"))
        resources = {f'{row["type"]}.{row["name"]}["{item["index_key"]}"]': item["attributes"]["id"]
                     for row in state["resources"] for item in row["instances"]}
        assert resources == imported
        if lineage is None:
            lineage = state["lineage"]
        assert state["lineage"] == lineage
        assert state["serial"] > serial
        serial = state["serial"]

        expected = {
            "service_url": "http://context-mcp.agent-context.svc.cluster.local:5100",
            "image": IMAGE, "content_bucket": "owned-fixture-bucket",
            "database": "owned_fixture_database", "knowledge_mode": "stored-content",
            "authority_activation": False,
            "runtime_role_arn": imported.get('terraform_data.role["runtime"]'),
        }
        assert state["outputs"]["configuration"]["value"] == expected
        assert json.loads(terraform("output", "-json", "configuration")) == expected
