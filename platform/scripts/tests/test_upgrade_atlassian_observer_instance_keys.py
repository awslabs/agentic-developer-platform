"""Observer instances must be addressable before role state exists (CLI import).

Exercise the real declarations with an empty local backend. Console evaluates
the policy's for_each expression without a plan or role state, reproducing the
unknown collection behind the import failure. Mocked plans check opt-in scope.
No import, apply, credentials, or AWS calls are used.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "modules/gateway/infra"


@unittest.skipUnless(shutil.which("terraform"), "Terraform is required (installed by upgrade CI)")
class ObserverInstanceKeysTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="adp-observer-keys-test-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.directory = Path(cls.temporary.name)
        source = (MODULE / "atlassian-setup-observer.tf").read_text()
        (cls.directory / "observer.tf").write_text(source)
        cls.policy_keys = re.search(
            r'resource "aws_iam_role_policy" "atlassian_setup_observer"\s*\{\s*for_each\s*=\s*([^\n]+)',
            source,
        )[1]
        version = re.search(
            r'aws\s*=\s*\{.*?version\s*=\s*"([^"]+)"',
            (MODULE / "versions.tf").read_text(), re.S,
        )[1]
        (cls.directory / "fixture.tf").write_text('''
terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "''' + version + '''" }
  }
}
variable "environment" { default = "test" }
variable "aws_region" { default = "us-east-1" }
data "aws_caller_identity" "current" {}
resource "aws_secretsmanager_secret" "atlassian_mcp_config" { name = "fixture-config" }
resource "aws_secretsmanager_secret" "atlassian_mcp_client" { name = "fixture-client" }
''')
        cls.environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("AWS_", "TF_VAR_"))
            and key not in {"TF_DATA_DIR", "TF_WORKSPACE", "TF_CLI_ARGS", "TF_CLI_ARGS_init", "TF_CLI_ARGS_console", "TF_CLI_ARGS_test"}
        }
        empty = cls.directory / "empty-config"
        empty.write_text("")
        cls.environment.update(
            AWS_CONFIG_FILE=str(empty), AWS_SHARED_CREDENTIALS_FILE=str(empty),
            AWS_EC2_METADATA_DISABLED="true", TF_IN_AUTOMATION="true", TF_INPUT="0",
            TF_DATA_DIR=str(cls.directory / ".terraform"), CHECKPOINT_DISABLE="1",
        )
        cls.run_terraform("init", "-backend=false", "-input=false", "-no-color")

    @classmethod
    def run_terraform(cls, *arguments, input_text=None):
        process = subprocess.run(
            ["terraform", *arguments], cwd=cls.directory, env=cls.environment,
            input=input_text, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=180,
        )
        if process.returncode:
            raise AssertionError(process.stdout + process.stderr)
        return process.stdout

    def test_policy_keys_resolve_without_role_state(self):
        for enabled, expected in [(False, []), (True, ["adapter", "core"])]:
            with self.subTest(enabled=enabled):
                expression = "jsonencode([for key, value in " + self.policy_keys + " : key])"
                output = self.run_terraform(
                    "console", "-no-color",
                    "-var=atlassian_mcp_setup_observer_roles_enabled=" + str(enabled).lower(),
                    input_text=expression + "\n",
                ).strip()
                self.assertNotIn("known after apply", output, "Import needs configured policy keys before role expansion")
                self.assertEqual(json.loads(json.loads(output)), expected)

    def test_disabled_and_enabled_plans_preserve_observer_scope(self):
        tests = self.directory / "tests"
        tests.mkdir()
        (tests / "observer.tftest.hcl").write_text('''
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
}
override_resource {
  target = aws_secretsmanager_secret.atlassian_mcp_config
  override_during = plan
  values = { arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture-config" }
}
override_resource {
  target = aws_secretsmanager_secret.atlassian_mcp_client
  override_during = plan
  values = { arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture-client" }
}
run "disabled_by_default" {
  command = plan
  assert {
    condition = length(aws_iam_role.atlassian_setup_observer) == 0 && length(aws_iam_role_policy.atlassian_setup_observer) == 0 && length(output.atlassian_setup_observer_role_arns) == 0
    error_message = "The default must create no observer roles or inline policies."
  }
}
run "enabled_observers" {
  command = plan
  variables { atlassian_mcp_setup_observer_roles_enabled = true }
  override_resource {
    target = aws_iam_role.atlassian_setup_observer["core"]
    override_during = plan
    values = { id = "observer-core" }
  }
  override_resource {
    target = aws_iam_role.atlassian_setup_observer["adapter"]
    override_during = plan
    values = { id = "observer-adapter" }
  }
  assert {
    condition = keys(aws_iam_role.atlassian_setup_observer) == ["adapter", "core"] && keys(aws_iam_role_policy.atlassian_setup_observer) == ["adapter", "core"]
    error_message = "Both original role and policy addresses must be retained."
  }
  assert {
    condition = alltrue([for key, policy in aws_iam_role_policy.atlassian_setup_observer : policy.role == "observer-${key}" && policy.name == "atlassian-setup-${key}-read"])
    error_message = "Each policy must still bind to its corresponding observer role."
  }
  assert {
    condition = alltrue([for key, role in aws_iam_role.atlassian_setup_observer : role.name == "adp-test-atlassian-mcp-observer-${key}" && jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == "repo:aws-e/adp:environment:adp-tools-deploy-test"])
    error_message = "Observer names and protected-environment trust must be unchanged."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.atlassian_setup_observer["core"].policy).Statement[0].Resource == ["arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture-config", "arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture-client"] && flatten([for statement in jsondecode(aws_iam_role_policy.atlassian_setup_observer["core"].policy).Statement : statement.Action]) == ["secretsmanager:GetSecretValue", "bedrock-agentcore:GetOauth2CredentialProvider", "bedrock-agentcore:ListTagsForResource", "bedrock-agentcore:GetWorkloadIdentity"]
    error_message = "Core must retain its exact configuration-read permissions."
  }
  assert {
    condition = flatten([for statement in jsondecode(aws_iam_role_policy.atlassian_setup_observer["adapter"].policy).Statement : statement.Action]) == ["bedrock-agentcore:GetWorkloadAccessTokenForUserId", "bedrock-agentcore:GetResourceOauth2Token"]
    error_message = "Adapter must retain only its original owner-token permissions."
  }
}
''')
        self.run_terraform("test", "-no-color")


if __name__ == "__main__":
    unittest.main()
