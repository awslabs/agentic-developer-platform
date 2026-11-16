mock_provider "aws" {
  mock_data "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/fixture-role" }
  }
  mock_data "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/test/gitlab-admin-token-fixture" }
  }
}

variables {
  account_id                = "123456789012"
  aws_region                = "us-east-1"
  environment               = "test"
  gateway_role_name         = "fixture-gateway"
  home_reconciler_role_name = "fixture-home"
  flow_engine_role_name     = "fixture-engine"
  webhook_role_name         = "fixture-webhook"
  gitlab_instance           = "https://gitlab.example.test"
  webhook_url               = "https://hooks.example.test/gitlab"
}

run "scoped_automation" {
  command = plan
  assert {
    condition     = aws_dynamodb_table.repositories.billing_mode == "PAY_PER_REQUEST" && aws_dynamodb_table.repositories.deletion_protection_enabled
    error_message = "Registry should scale with demand and retain ownership tombstones."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.webhook.policy).Statement[0].Action == "dynamodb:GetItem" && length(jsondecode(aws_iam_role_policy.webhook.policy).Statement) == 1
    error_message = "Ingress must not receive bot credentials or registry writes."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.reader["gateway"].policy).Statement[1].Resource == "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/test/gitlab-automation/project-*"
    error_message = "Gateway credential reads must stay in the automatic project namespace."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.reconciler.policy).Statement[1].Condition.StringEquals["aws:RequestTag/Purpose"] == "product-automation"
    error_message = "Secret creation requires ownership tags."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.reconciler.policy).Statement[3].Action == "secretsmanager:DescribeSecret" && !can(jsondecode(aws_iam_role_policy.reconciler.policy).Statement[3].Condition)
    error_message = "Metadata lookup must also authorize an absent, not-yet-tagged secret container."
  }
  assert {
    condition     = jsondecode(aws_dynamodb_resource_policy.repositories.policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"] == data.aws_iam_role.home.arn
    error_message = "Only the isolated home reconciler may write registrations."
  }
}
