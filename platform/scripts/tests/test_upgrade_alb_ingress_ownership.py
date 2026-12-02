"""Exercise ownership and legacy state migration with Terraform's mocked provider.

No AWS calls or real infrastructure are used. The legacy fixture is the actual
module with its former count-based rule declaration, applied only to test state.
Verbose JSON plans establish actions/native IDs, not just rendered source text.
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
MODULE = ROOT / "modules/gateway/infra/modules/api-gateway"
GROUPS = [f"sg-{index:017x}" for index in range(16)]
CLUSTER = "adp-test-eks-cluster"
STACK = "adp-gateway/bedrockgateway"
TAGS = {"eks:eks-cluster-name": CLUSTER, "ingress.eks.amazonaws.com/stack": STACK}
FRONTEND = {
    "id": GROUPS[0], "arn": f"arn:aws:ec2:us-east-1:123456789012:security-group/{GROUPS[0]}", "vpc_id": "vpc-fixture",
    "tags": {**TAGS, "ingress.eks.amazonaws.com/resource": "ManagedLBSecurityGroup"},
}
NATIVE_ID = "sgr-00000000000000001"
NATIVE_RULE = {
    "id": NATIVE_ID, "security_group_rule_id": NATIVE_ID,
    "arn": f"arn:aws:ec2:us-east-1:123456789012:security-group-rule/{NATIVE_ID}",
    "security_group_id": GROUPS[0], "is_egress": False, "ip_protocol": "tcp",
    "from_port": 80, "to_port": 80, "cidr_ipv4": "0.0.0.0/0", "cidr_ipv6": "",
    "prefix_list_id": "", "referenced_security_group_id": "",
}
ALB = {
    "internal": True, "load_balancer_type": "application", "vpc_id": "vpc-fixture",
    "tags": TAGS, "security_groups": GROUPS[:2],
}
VARIABLES = {
    "environment": "test", "name_prefix": "gateway-test", "aws_region": "us-east-1",
    "vpc_id": "vpc-fixture", "private_subnet_ids": ["subnet-fixture"],
    "internal_alb_arn": "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/fixture/abc123",
    "internal_alb_dns": "fixture.example.invalid", "eks_cluster_name": CLUSTER,
    "alb_security_group_ids": GROUPS[:2],
    "edge_provenance_secret": "fixture-provenance-01234567890123456789012345678901",
}


def attributes(values):
    return "\n".join(f"{key} = {json.dumps(value)}" for key, value in values.items())


def overrides(frontend=None, alb=None, rule=NATIVE_RULE):
    result = ""
    if frontend is not None:
        result += ('override_data {\n target = data.aws_security_group.edge_ingress['
                   + json.dumps(GROUPS[0]) + ']\n values = ' + json.dumps(frontend) + '\n}\n')
    if frontend is not None and frontend["tags"].get("ingress.eks.amazonaws.com/resource") == "ManagedLBSecurityGroup":
        ids = [NATIVE_ID] if rule is not None else []
        result += ('override_data {\n target = data.aws_vpc_security_group_rules.edge_frontend['
                   + json.dumps(GROUPS[0]) + ']\n values = ' + json.dumps({"ids": ids}) + '\n}\n')
        if rule is not None:
            result += ('override_data {\n target = data.aws_vpc_security_group_rule.edge_frontend['
                       + json.dumps(NATIVE_ID) + ']\n values = ' + json.dumps(rule) + '\n}\n')
    if alb is not None:
        result += ('override_data {\n target = data.aws_lb.edge_ingress[0]\n values = '
                   + json.dumps(alb) + '\n}\n')
    return result


@unittest.skipUnless(shutil.which("terraform"), "Terraform is required (installed by upgrade CI)")
class AlbIngressOwnershipTests(unittest.TestCase):
    def test_edge_ownership_and_real_legacy_state_migrations(self):
        self.check_ownership_and_real_legacy_state_migrations("edge")

    def test_internal_ownership_and_real_legacy_state_migrations(self):
        self.check_ownership_and_real_legacy_state_migrations("internal")

    def check_ownership_and_real_legacy_state_migrations(self, plane):
        rule_name = "internal_plane_alb_from_vpc_link" if plane == "internal" else "alb_from_vpc_link"
        with tempfile.TemporaryDirectory(prefix="adp-alb-test-") as temporary:
            root = Path(temporary)
            legacy = root / "legacy"
            legacy.mkdir()
            for source in MODULE.glob("*.tf"):
                shutil.copy2(source, root / source.name)
                if source.name not in {"alb-ingress-ownership.tf", "alb-ingress-moved.tf"}:
                    shutil.copy2(source, legacy / source.name)
            old_main = (legacy / "main.tf").read_text()
            old_main = old_main.replace("for_each = local.alb_owned_ingress_groups", "count = length(var.alb_security_group_ids)")
            old_main = old_main.replace("for_each = local.internal_plane_owned_ingress_groups", "count = length(local.internal_plane_only_sg_ids)")
            edge, internal = old_main.split('resource "aws_security_group_rule" "internal_plane_alb_from_vpc_link"', 1)
            edge = edge.replace("security_group_id        = each.value", "security_group_id        = var.alb_security_group_ids[count.index]")
            internal = internal.replace("security_group_id        = each.value", "security_group_id        = local.internal_plane_only_sg_ids[count.index]")
            old_main = edge + 'resource "aws_security_group_rule" "internal_plane_alb_from_vpc_link"' + internal
            (legacy / "main.tf").write_text(old_main)
            # Exercise the provider selected by the real gateway, not whichever
            # AWS release happens to be newest when this fixture initializes.
            versions = (MODULE.parents[1] / "versions.tf").read_text()
            aws_version = re.search(r'aws\s*=\s*\{.*?version\s*=\s*"([^"]+)"', versions, re.S)[1]
            (root / "test-provider.tf").write_text(
                'terraform {\n required_providers {\n aws = { source = "hashicorp/aws", version = '
                + json.dumps(aws_version) + ' }\n }\n}\n')
            header = '''mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\\"Version\\":\\"2012-10-17\\",\\"Statement\\":[]}" }
  }
  mock_data "aws_security_group" {
    defaults = { tags = { "ingress.eks.amazonaws.com/resource" = "ManagedBackendSecurityGroup" } }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/fixture" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:fixture" }
  }
}
override_resource {
  target = aws_apigatewayv2_vpc_link.main
  override_during = plan
  values = { id = "fixture-link", arn = "arn:aws:apigateway:us-east-1::vpclinks/fixture-link", region = "us-east-1", tags_all = {} }
}
override_resource {
  target = aws_security_group.vpc_link
  override_during = plan
  values = { id = "sg-vpc-link", arn = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-vpc-link", name = "gateway-test-vpc-link-v2-fixture", owner_id = "123456789012", region = "us-east-1", tags_all = {} }
}
'''
            header += "variables {\n" + attributes(VARIABLES) + "\n}\n"
            runs = []
            expected_migrations = {}
            # Exercise every supported legacy index and removal at either end
            # of the usual pair. No count index can be silently renumbered.
            for name, groups, frontend in [
                ("pair", GROUPS[:2], FRONTEND),
                ("reversed", list(reversed(GROUPS[:2])), FRONTEND),
                ("sixteen", GROUPS, FRONTEND),
                ("other_owner", GROUPS, None),
            ]:
                runs.append(f'''run "legacy_{name}" {{
  command = apply
  state_key = "{name}"
  module {{ source = "./legacy" }}
  variables {{ alb_security_group_ids = {json.dumps(groups)} }}
}}''')
                lb = {**ALB, "security_groups": groups}
                retained = [str(i) for i, group in enumerate(groups) if frontend is None or group != GROUPS[0]]
                runs.append(f'''run "migrate_{name}" {{
  command = plan
  state_key = "{name}"
  variables {{ alb_security_group_ids = {json.dumps(groups)} }}
  {overrides(frontend, lb)}
  assert {{
    condition = toset(keys(aws_security_group_rule.alb_from_vpc_link)) == toset({json.dumps(retained)})
    error_message = "Retained rules must preserve original list indexes."
  }}
  assert {{
    condition = alltrue([for rule in aws_security_group_rule.alb_from_vpc_link : rule.source_security_group_id == "sg-vpc-link" && rule.from_port == 80 && rule.to_port == 80 && rule.protocol == "tcp"])
    error_message = "Every retained ingress tuple must be unchanged."
  }}
}}''')
                expected_migrations[f"migrate_{name}"] = (groups, frontend is not None)

            # Once the redundant frontend rule is absent, a second plan must
            # never recreate it. Keep the backend's original native identity.
            for name, command in (("settle_pair", "apply"), ("steady_pair", "plan")):
                runs.append(f'''run "{name}" {{
  command = {command}
  state_key = "pair"
  {overrides(FRONTEND, ALB)}
}}''')
            runs.append(f'''run "fresh_controller_frontend" {{
  command = plan
  {overrides(FRONTEND, ALB)}
  assert {{
    condition = keys(aws_security_group_rule.alb_from_vpc_link) == ["1"]
    error_message = "A fresh install must never create the competing frontend rule."
  }}
}}''')

            # Missing/non-Auto ownership preserves all existing Terraform rules.
            for name, tags in [("untagged", {}), ("other_controller", {"elbv2.k8s.aws/cluster": CLUSTER})]:
                runs.append(f'''run "{name}" {{
  command = plan
  {overrides({**FRONTEND, "tags": tags}, ALB)}
  assert {{
    condition = length(aws_security_group_rule.alb_from_vpc_link) == 2
    error_message = "Non-Auto ownership must retain both rules."
  }}
}}''')
            invalid = []
            for field, value in [("vpc_id", "vpc-foreign"), ("arn", FRONTEND["arn"].replace("123456789012", "999999999999"))]:
                invalid.append(("sg_" + field, {**FRONTEND, field: value}, ALB, {}))
            for field, value in [("eks:eks-cluster-name", "foreign"), ("ingress.eks.amazonaws.com/stack", "foreign")]:
                invalid.append(("sg_tag_" + str(len(invalid)), {**FRONTEND, "tags": {**FRONTEND["tags"], field: value}}, ALB, {}))
                invalid.append(("sg_missing_tag_" + str(len(invalid)), {**FRONTEND, "tags": {k: v for k, v in FRONTEND["tags"].items() if k != field}}, ALB, {}))
                invalid.append(("alb_tag_" + str(len(invalid)), FRONTEND, {**ALB, "tags": {**TAGS, field: value}}, {}))
            for field, value in [("internal", False), ("load_balancer_type", "network"), ("vpc_id", "vpc-foreign"), ("security_groups", [GROUPS[0]])]:
                invalid.append(("alb_" + field, FRONTEND, {**ALB, field: value}, {}))
            invalid.append(("no_cluster_binding", FRONTEND, ALB, {"eks_cluster_name": ""}))
            invalid.append(("wrong_alb_account", FRONTEND, ALB, {"internal_alb_arn": VARIABLES["internal_alb_arn"].replace("123456789012", "999999999999")}))
            for name, changes in [
                ("narrowed", {"cidr_ipv4": "10.0.0.0/8"}),
                ("ipv6_only", {"cidr_ipv4": "", "cidr_ipv6": "::/0"}),
                ("wrong_port", {"from_port": 443, "to_port": 443}),
                ("port_range", {"from_port": 0, "to_port": 65535}),
                ("wrong_protocol", {"ip_protocol": "udp"}),
                ("egress_permission", {"is_egress": True}),
                ("foreign_group_permission", {"security_group_id": GROUPS[1]}),
            ]:
                rule = {**NATIVE_RULE, **changes}
                invalid.append((name, FRONTEND, ALB, {}, rule))
            invalid.append(("absent_permission", FRONTEND, ALB, {}, None))
            for case in invalid:
                name, frontend, lb, variables = case[:4]
                rule = case[4] if len(case) == 5 else NATIVE_RULE
                runs.append(f'''run "refuse_{name}" {{
  command = plan
  variables {{ {attributes(variables)} }}
  {overrides(frontend, lb, rule)}
  expect_failures = [data.aws_lb.edge_ingress]
}}''')
            for name, groups in [("duplicate", [GROUPS[0], GROUPS[0]]), ("over_service_limit", GROUPS + ["sg-000000000000000ff"])]:
                runs.append(f'''run "refuse_{name}" {{
  command = plan
  variables {{ alb_security_group_ids = {json.dumps(groups)} }}
  expect_failures = [var.alb_security_group_ids]
}}''')
            runs.append('''run "unwired_first_install" {
  command = plan
  variables { alb_security_group_ids = [] }
  assert {
    condition = length(data.aws_lb.edge_ingress) == 0 && length(data.aws_security_group.edge_ingress) == 0 && length(aws_security_group_rule.alb_from_vpc_link) == 0
    error_message = "First install must not read an ALB before it exists."
  }
}''')
            tests = root / "tests"
            tests.mkdir()
            rendered = header + "\n".join(runs)
            if plane == "internal":
                for old, new in (("alb_security_group_ids", "internal_plane_alb_security_group_ids"),
                                 ("internal_alb_arn", "internal_plane_alb_arn"),
                                 ("internal_alb_dns", "internal_plane_alb_dns"),
                                 ("alb_from_vpc_link", "internal_plane_alb_from_vpc_link"),
                                 ("edge_ingress", "internal_ingress"), ("edge_frontend", "internal_frontend"),
                                 (STACK, STACK + "-internal")):
                    rendered = rendered.replace(old, new)
                shared_groups = [GROUPS[-1], *GROUPS[:2]]
                shared_variables = {
                    "alb_security_group_ids": [GROUPS[-1]],
                    "internal_alb_arn": VARIABLES["internal_alb_arn"],
                    "internal_plane_alb_security_group_ids": shared_groups,
                }
                internal_overrides = overrides(FRONTEND, {**ALB, "security_groups": shared_groups})
                internal_overrides = internal_overrides.replace("edge_ingress", "internal_ingress")
                internal_overrides = internal_overrides.replace("edge_frontend", "internal_frontend")
                internal_overrides = internal_overrides.replace(STACK, STACK + "-internal")
                rendered += f'''\nrun "legacy_shared" {{
  command = apply
  state_key = "shared"
  module {{ source = "./legacy" }}
  variables {{
    {attributes(shared_variables)}
  }}
}}
run "migrate_shared" {{
  command = plan
  state_key = "shared"
  variables {{
    {attributes(shared_variables)}
  }}
  {internal_overrides}
  {overrides(alb={**ALB, "security_groups": [GROUPS[-1]]})}
  assert {{
    condition = keys(aws_security_group_rule.internal_plane_alb_from_vpc_link) == ["1"] && aws_security_group_rule.internal_plane_alb_from_vpc_link["1"].security_group_id == {json.dumps(GROUPS[1])}
    error_message = "Internal indexes must come from the unique list, not the full attachment list."
  }}
}}
'''
                expected_migrations["migrate_shared"] = (GROUPS[:2], True)
                for name, command in (("settle_shared", "apply"), ("steady_shared", "plan")):
                    rendered += f'''run "{name}" {{
  command = {command}
  state_key = "shared"
  variables {{
    {attributes(shared_variables)}
  }}
  {internal_overrides}
  {overrides(alb={**ALB, "security_groups": [GROUPS[-1]]})}
}}
'''
            (tests / "ownership.tftest.hcl").write_text(rendered)
            environment = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
            environment.update(AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                               AWS_SHARED_CREDENTIALS_FILE=os.devnull, TF_IN_AUTOMATION="true")
            for command in [["terraform", "init", "-backend=false", "-input=false", "-no-color"],
                            ["terraform", "test", "-json", "-verbose", "-filter=tests/ownership.tftest.hcl"]]:
                process = subprocess.run(command, cwd=root, env=environment, text=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
                self.assertEqual(process.returncode, 0, process.stdout[-25000:])
            # Keep only the plans under assertion; verbose mock plans contain
            # large API definitions that need not all remain decoded in memory.
            plans = {}
            wanted = set(expected_migrations) | {"steady_pair", "steady_shared"}
            run_count = 0
            for line in process.stdout.splitlines():
                if not line.startswith("{"):
                    continue
                event = json.loads(line)
                if event.get("type") == "test_run" and event.get("test_run", {}).get("status") == "pass":
                    run_count += 1
                if event.get("type") == "test_plan" and event.get("@testrun") in wanted:
                    plans[event["@testrun"]] = event["test_plan"]
            for name, (groups, retire_frontend) in expected_migrations.items():
                with self.subTest(migration=name):
                    changes = {row["address"]: row for row in plans[name]["resource_changes"]
                               if row["address"].startswith(f"aws_security_group_rule.{rule_name}[")}
                    self.assertEqual(len(changes), len(groups))
                    for index, group in enumerate(groups):
                        row = changes[f'aws_security_group_rule.{rule_name}["{index}"]']
                        self.assertEqual(row["previous_address"], f"aws_security_group_rule.{rule_name}[{index}]")
                        before, after = row["change"]["before"], row["change"]["after"]
                        self.assertEqual(before["security_group_id"], group)
                        self.assertTrue(before["security_group_rule_id"])
                        if retire_frontend and group == GROUPS[0]:
                            self.assertEqual(row["change"]["actions"], ["delete"])
                            self.assertIsNone(after)
                        else:
                            self.assertEqual(row["change"]["actions"], ["no-op"])
                            self.assertEqual(after, before)
                    if name == "migrate_shared":
                        network = [row for row in plans[name]["resource_changes"]
                                   if row["address"] in {'aws_security_group_rule.alb_from_vpc_link["0"]',
                                                         "aws_security_group.vpc_link"}]
                        self.assertEqual(len(network), 2)
                        self.assertTrue(all(row["change"]["actions"] == ["no-op"] for row in network), network)
                        self.assertTrue(all(row["change"]["before"] == row["change"]["after"] for row in network))
            steady = [row for row in plans["steady_pair"]["resource_changes"]
                      if row["type"] in {"aws_security_group_rule", "aws_security_group"}]
            self.assertTrue(steady)
            self.assertTrue(all(row["change"]["actions"] == ["no-op"] for row in steady), steady)
            self.assertEqual([row["address"] for row in steady if row["type"] == "aws_security_group_rule"],
                             [f'aws_security_group_rule.{rule_name}["1"]'])
            if plane == "internal":
                steady_shared = [row for row in plans["steady_shared"]["resource_changes"]
                                 if row["type"] in {"aws_security_group_rule", "aws_security_group"}]
                self.assertEqual(len(steady_shared), 3)
                self.assertTrue(all(row["change"]["actions"] == ["no-op"] for row in steady_shared), steady_shared)
            if evidence := os.environ.get("ADP_ALB_TEST_EVIDENCE_DIR"):
                destination = Path(evidence)
                destination.mkdir(parents=True, exist_ok=True)
                (destination / f"{plane}-mock-network-plans.json").write_text(json.dumps({
                    "provider_version": aws_version, "passed_runs": run_count,
                    "plans": {name: [row for row in plan["resource_changes"]
                                     if row["type"] in {"aws_security_group_rule", "aws_security_group"}]
                              for name, plan in plans.items()},
                }, indent=2) + "\n")


@unittest.skipUnless(shutil.which("terraform"), "Terraform is required (installed by upgrade CI)")
class ParentDependencyTests(unittest.TestCase):
    def test_pending_cognito_change_keeps_both_alb_ownership_reads_in_the_full_plan(self):
        # The child-only tests above cannot see module-wide dependencies at the
        # gateway root. Preserve that actual parent wiring in this fixture.
        source = (MODULE.parents[1] / "main.tf").read_text()
        parent = re.search(r'^module "api_gateway" \{(.*?)^\}', source, re.M | re.S)[1]
        cognito = re.search(r'^\s*cognito_user_pool_arn\s*=\s*(.*)$', parent, re.M)[1]
        dependency = re.search(r'^\s*depends_on\s*=\s*(.*)$', parent, re.M)
        dependency = "depends_on = " + dependency[1] if dependency else ""
        broker_parent = re.search(r'^module "github_auth_broker" \{(.*?)^\}', source, re.M | re.S)[1]
        broker_wiring = "\n".join(re.search(r'^\s*' + key + r'\s*=\s*.*$', broker_parent, re.M)[0]
                                  for key in ("cognito_user_pool_id", "cognito_user_pool_arn", "cognito_client_id", "frontend_url"))
        broker_dependency = re.search(r'^\s*depends_on\s*=\s*(.*)$', broker_parent, re.M)
        broker_dependency = "depends_on = " + broker_dependency[1] if broker_dependency else ""
        with tempfile.TemporaryDirectory(prefix="adp-alb-parent-test-") as temporary:
            root = Path(temporary)
            child = root / "api-gateway"
            child.mkdir()
            for path in MODULE.glob("*.tf"):
                shutil.copy2(path, child / path.name)
            (child / "test-outputs.tf").write_text('''output "owned_ingress_keys" {
  value = {
    edge = keys(local.alb_owned_ingress_groups)
    internal = keys(local.internal_plane_owned_ingress_groups)
  }
}
''')
            cognito_dir = root / "cognito"
            cognito_dir.mkdir()
            # A stable pool ARN plus an unrelated changed trigger has the same
            # Terraform dependency semantics as the real Cognito code update.
            (cognito_dir / "main.tf").write_text('''variable "revision" { type = string }
resource "terraform_data" "pool" { input = "arn:aws:cognito-idp:us-east-1:123456789012:userpool/us-east-1_fixture" }
resource "terraform_data" "trigger" { input = var.revision }
output "cognito_user_pool_arn" { value = terraform_data.pool.output }
output "cognito_user_pool_id" { value = "us-east-1_fixture" }
output "cognito_user_pool_client_id" { value = "fixture-client" }
''')
            cloudfront = root / "cloudfront"
            cloudfront.mkdir()
            (cloudfront / "main.tf").write_text('''variable "revision" { type = string }
resource "terraform_data" "distribution" { input = "frontend.example.invalid" }
resource "terraform_data" "unrelated" { input = var.revision }
output "distribution_domain_name" { value = terraform_data.distribution.output }
''')
            broker = root / "github-auth-broker"
            broker.mkdir()
            for path in (MODULE.parent / "github-auth-broker").glob("*.tf"):
                shutil.copy2(path, broker / path.name)
            (broker / "test-outputs.tf").write_text('output "broker_logs_policy" { value = aws_iam_role_policy.broker_logs.policy }\n')
            seed = root / "seed"
            seed.mkdir()
            (seed / "main.tf").write_text('''module "cognito" {
  source = "../cognito"
  revision = "old-trigger-code"
}
module "cloudfront" {
  source = "../cloudfront"
  revision = "old-cdn-setting"
}
''')
            versions = (MODULE.parents[1] / "versions.tf").read_text()
            version = re.search(r'aws\s*=\s*\{.*?version\s*=\s*"([^"]+)"', versions, re.S)[1]
            inputs = {**VARIABLES,
                      "internal_plane_alb_arn": VARIABLES["internal_alb_arn"] + "-internal",
                      "internal_plane_alb_dns": "internal.example.invalid",
                      "internal_plane_alb_security_group_ids": [GROUPS[2], GROUPS[1]]}
            (root / "main.tf").write_text('''terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = %s }
    archive = { source = "hashicorp/archive" }
    random = { source = "hashicorp/random" }
  }
}
variable "frontend_domain_name" { default = "" }
module "cognito" {
  source = "./cognito"
  revision = "new-trigger-code"
}
module "cloudfront" {
  source = "./cloudfront"
  revision = "new-cdn-setting"
}
module "api_gateway" {
  source = "./api-gateway"
  count = 1
  %s
  cognito_user_pool_arn = %s
  %s
}
module "github_auth_broker" {
  source = "./github-auth-broker"
  count = 1
  environment = "test"
  name_prefix = "gateway-test"
  aws_region = "us-east-1"
  github_oauth_secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture"
  lambda_artifact_bucket = "fixture-artifacts"
  allowlist_mode = "platform"
  %s
  %s
}
''' % (json.dumps(version), attributes(inputs), cognito, dependency, broker_wiring, broker_dependency))
            mocks = '''mock_provider "aws" {
  mock_data "aws_caller_identity" { defaults = { account_id = "123456789012" } }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\\"Version\\":\\"2012-10-17\\",\\"Statement\\":[]}" }
  }
  mock_data "aws_security_group" {
    defaults = { tags = { "ingress.eks.amazonaws.com/resource" = "ManagedBackendSecurityGroup" } }
  }
  mock_resource "aws_iam_role" { defaults = { arn = "arn:aws:iam::123456789012:role/fixture" } }
  mock_resource "aws_cloudwatch_log_group" { defaults = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:fixture" } }
}
mock_provider "archive" {}
mock_provider "random" {}
'''
            bound = overrides(FRONTEND, ALB)
            internal = overrides(FRONTEND, {**ALB, "security_groups": [GROUPS[0], GROUPS[1]]})
            internal = (internal.replace("edge_ingress", "internal_ingress").replace("edge_frontend", "internal_frontend")
                        .replace(GROUPS[0], GROUPS[2]).replace(STACK, STACK + "-internal")
                        .replace(NATIVE_ID, "sgr-00000000000000002"))
            bound = (bound + internal).replace("target = data.", "target = module.api_gateway[0].data.")
            tests = root / "tests"
            tests.mkdir()
            (tests / "parent.tftest.hcl").write_text(mocks + '''
run "prior_cognito" {
  command = apply
  state_key = "upgrade"
  module { source = "./seed" }
}
run "full_upgrade" {
  command = plan
  state_key = "upgrade"
  %s
  assert {
    condition = module.api_gateway[0].owned_ingress_keys.edge == ["1"] && module.api_gateway[0].owned_ingress_keys.internal == []
    error_message = "Both planes must verify Auto Mode ownership before selecting rules in the same full plan."
  }
  assert {
    condition = jsondecode(module.github_auth_broker[0].broker_logs_policy).Statement[0].Resource == "arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/gateway-test-github-auth-broker:*"
    error_message = "An unrelated Cognito or CDN change must not make the broker's logging permissions unknown."
  }
}
''' % bound)
            environment = {key: value for key, value in os.environ.items() if not key.startswith("AWS_")}
            environment.update(AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                               AWS_SHARED_CREDENTIALS_FILE=os.devnull, TF_IN_AUTOMATION="true")
            init = subprocess.run(["terraform", "init", "-backend=false", "-input=false", "-no-color"],
                                  cwd=root, env=environment, text=True, capture_output=True, timeout=300)
            self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
            result = subprocess.run(["terraform", "test", "-json", "-verbose", "-filter=tests/parent.tftest.hcl"],
                                    cwd=root, env=environment, text=True, capture_output=True, timeout=300)
            self.assertEqual(result.returncode, 0, result.stdout[-20000:] + result.stderr)
            plans = [json.loads(line)["test_plan"] for line in result.stdout.splitlines()
                     if line.startswith("{") and json.loads(line).get("type") == "test_plan"
                     and json.loads(line).get("@testrun") == "full_upgrade"]
            self.assertEqual(len(plans), 1)
            changes = {row["address"]: row["change"] for row in plans[0]["resource_changes"]}
            self.assertEqual(changes["module.cognito.terraform_data.trigger"]["actions"], ["update"])
            self.assertTrue(changes["module.cognito.terraform_data.trigger"]["after_unknown"]["output"])
            self.assertEqual(changes["module.cognito.terraform_data.pool"]["actions"], ["no-op"])
            self.assertEqual(changes["module.cloudfront.terraform_data.unrelated"]["actions"], ["update"])
            self.assertFalse([address for address, change in changes.items()
                              if address.startswith(("module.api_gateway[0].data.", "module.github_auth_broker[0].data."))
                              and change["actions"] == ["read"]])


if __name__ == "__main__":
    unittest.main()
