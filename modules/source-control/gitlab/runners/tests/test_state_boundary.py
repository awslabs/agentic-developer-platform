"""Check runner ownership against the reviewed RC11 instance source boundary."""

import re
import subprocess
import unittest
from pathlib import Path

import yaml

RUNNERS = Path(__file__).resolve().parents[1]
GITLAB = RUNNERS.parent
REPO = next(parent for parent in RUNNERS.parents if (parent / ".git").exists())
# Explicitly reviewed RC11 source, including later instance backup, identity and
# network changes. Advancing this baseline requires a new instance-source review;
# never derive it from HEAD or skip the unchanged/untracked source assertions.
REVIEWED_INSTANCE_BASELINE = "b93f5ca065f57e18103b1265783a26b8ba819096"


def blocks(source):
    return set(re.findall(r'^\s*(resource|data|module)\s+"([^"]+)"(?:\s+"([^"]+)")?\s*\{',
                          source, flags=re.MULTILINE))


class StateBoundaryTests(unittest.TestCase):
    def test_ci_fetches_reviewed_baseline_and_runs_boundary_checks(self):
        document = yaml.load((REPO / ".github/workflows/gitlab-runners-check.yml").read_text(), Loader=yaml.BaseLoader)
        steps = document["jobs"]["check"]["steps"]
        checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], "0")
        self.assertTrue(any('python3 -m pytest modules/source-control/gitlab/runners/tests/test_state_boundary.py -q'
                            in step.get("run", "") for step in steps))

    def test_runners_have_their_own_s3_backend(self):
        versions = (RUNNERS / "versions.tf").read_text()
        backend = (REPO / "environments/dev/modules/gitlab-runners-backend.tfvars.example").read_text()
        instance_backend = (REPO / "environments/dev/modules/gitlab-backend.tfvars").read_text()
        self.assertEqual(versions.count('backend "s3" {}'), 1)
        self.assertEqual(re.findall(r'^key\s*=\s*"([^"]+)"', backend, re.MULTILINE),
                         ["dev/modules/gitlab-runners/terraform.tfstate"])
        self.assertIn('encrypt = true', backend)
        self.assertNotIn('key = ', versions)
        self.assertNotIn('dev/modules/gitlab-runners/terraform.tfstate', instance_backend)
        self.assertIn('dev/modules/gitlab/terraform.tfstate', instance_backend)

    def test_cross_stack_discovery_is_read_only_and_group_bindings_are_inputs(self):
        sources = "\n".join(path.read_text() for path in sorted(RUNNERS.glob("*.tf")))
        declarations = blocks(sources)
        self.assertFalse(any(kind == "module" for kind, _, _ in declarations))
        self.assertEqual({(name, identifier) for kind, name, identifier in declarations
                          if kind == "data" and name == "terraform_remote_state"},
                         {("terraform_remote_state", "platform"),
                          ("terraform_remote_state", "qualification_owner")})
        self.assertFalse(any(kind == "resource" and name in (
            "aws_instance", "aws_lb", "aws_secretsmanager_secret", "aws_secretsmanager_secret_version")
            for kind, name, _ in declarations))
        self.assertEqual({identifier for kind, name, identifier in declarations
                          if kind == "resource" and name == "aws_ssm_parameter"},
                         {"manager_alive", "registration_receipt"})
        self.assertEqual({identifier for kind, name, identifier in declarations
                          if kind == "data" and name == "aws_ssm_parameter"},
                         {"runner_url", "ca_secret_arn", "gateway_url"})
        main = (RUNNERS / "main.tf").read_text()
        self.assertIn('for group_id, group in var.groups', main)
        self.assertIn('backend = "s3"', main)
        self.assertIn('key    = var.platform_state.key', main)
        self.assertEqual(main.count('with_decryption = false'), 3)
        normalized_main = re.sub(r"\s+", " ", main)
        self.assertIn('data "aws_ssm_parameter" "gateway_url" { '
                      'name = "/adp/${var.environment}/gateway/apigw-invoke-url" '
                      'with_decryption = false', normalized_main)
        variables = (RUNNERS / "variables.tf").read_text()
        self.assertIn('var.platform_state.key == "${var.environment}/platform/terraform.tfstate"', variables)

    def test_qualification_discovery_preserves_original_owner_and_retained_groups(self):
        qualification = re.sub(r"\s+", " ", (RUNNERS / "qualification.tf").read_text())
        self.assertIn('data "terraform_remote_state" "qualification_owner" { '
                      'count = var.qualification_run_id == null ? 0 : 1 backend = "s3" config = { '
                      'bucket = var.platform_state.bucket '
                      'key = "${var.environment}/modules/gitlab-runners/terraform.tfstate" '
                      'region = var.aws_region } }', qualification)
        scope = qualification.split('resource "terraform_data" "qualification_scope" {', 1)[1]
        for required in (
            'count = var.qualification_run_id == null ? 0 : 1',
            'var.deployment_role_arn == null && var.qualification_parent != null &&',
            'var.platform_state.bucket == "adp-terraform-state-${data.aws_caller_identity.current.account_id}" &&',
            'try(data.terraform_remote_state.qualification_owner[0].outputs.group_tenant_bindings[var.qualification_parent.group_id].tenant_id == var.qualification_parent.tenant_id, false) &&',
            'length(setintersection(toset(keys(var.groups)), toset(keys(try(data.terraform_remote_state.qualification_owner[0].outputs.group_tenant_bindings, {}))))) == 0',
        ):
            self.assertIn(required, scope)

    def test_instance_source_has_not_changed_since_reviewed_rc11(self):
        instance = str((GITLAB / "infra").relative_to(REPO))
        diff = subprocess.run(["git", "diff", "--name-only", REVIEWED_INSTANCE_BASELINE, "--", instance],
                              cwd=REPO, capture_output=True, text=True, check=True)
        untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "--", instance],
                                   cwd=REPO, capture_output=True, text=True, check=True)
        self.assertEqual(diff.stdout.strip(), "", "GitLab instance Terraform changed since reviewed RC11")
        self.assertEqual(untracked.stdout.strip(), "", "Untracked instance Terraform sources found")


if __name__ == "__main__":
    unittest.main()
