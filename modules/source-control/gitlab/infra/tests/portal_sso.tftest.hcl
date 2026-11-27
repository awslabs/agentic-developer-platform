mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/example-gateway" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/example-reconciler" }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:example-000000" }
  }
  mock_resource "aws_lb" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/gitlab/0000000000000000"
    }
  }
  mock_resource "aws_lb_target_group" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/gitlab/0000000000000000"
    }
  }
  mock_resource "aws_lb_listener" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/app/gitlab/0000000000000000/0000000000000000"
    }
  }
}

override_data {
  target = data.terraform_remote_state.platform
  values = {
    outputs = {
      vpc_id             = "vpc-00000000000000000"
      vpc_cidr_block     = "10.0.0.0/16"
      private_subnet_ids = ["subnet-00000000000000001"]
    }
  }
}

variables {
  environment                      = "test"
  gitlab_domain                    = "gitlab.example.test"
  route53_zone_name                = "example.test"
  cognito_user_pool_id             = "us-east-1_TestPool"
  cognito_domain                   = "adp-test"
  gateway_role_name                = "example-gateway"
  portal_operator_role_arns        = ["arn:aws:iam::123456789012:role/example-operator"]
  eks_oidc_provider_arn            = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE"
  reconciler_database_resource_arn = "arn:aws:rds-db:us-east-1:123456789012:dbuser:db-EXAMPLE/adp"
}

run "separate_reconciler_and_gateway_credentials" {
  command = apply

  variables {
    secretsmanager_endpoint_security_group_ids = ["sg-00000000000000001"]
  }

  assert {
    condition     = output.release_configuration.flow_engine_role_name == "" && length(data.aws_iam_role.portal_engine) == 0
    error_message = "Fresh GitLab installation must leave engine access unselected unless explicitly configured."
  }

  assert {
    condition = (
      aws_security_group_rule.secretsmanager_endpoint_from_gitlab["sg-00000000000000001"].source_security_group_id == aws_security_group.instance.id &&
      aws_security_group_rule.secretsmanager_endpoint_from_gitlab["sg-00000000000000001"].protocol == "tcp" &&
      aws_security_group_rule.secretsmanager_endpoint_from_gitlab["sg-00000000000000001"].from_port == 443 &&
      aws_security_group_rule.secretsmanager_endpoint_from_gitlab["sg-00000000000000001"].to_port == 443
    )
    error_message = "Private endpoint bootstrap access must admit only HTTPS from the GitLab instance security group."
  }

  assert {
    condition = (
      jsondecode(aws_secretsmanager_secret_policy.gateway_signing_key[0].policy).Statement[0].Effect == "Deny" &&
      toset(jsondecode(aws_secretsmanager_secret_policy.gateway_signing_key[0].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"]) ==
      toset(["arn:aws:iam::123456789012:role/example-gateway", "arn:aws:iam::123456789012:role/example-operator"]) &&
      !contains(jsondecode(aws_secretsmanager_secret_policy.reconciler_admin[0].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], "arn:aws:iam::123456789012:role/example-gateway")
    )
    error_message = "Secret policies must deny legacy broad readers and keep the gateway outside administrator access."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.gateway_signing_key[0].policy).Statement[1].Effect == "Deny" && jsondecode(aws_iam_role_policy.gateway_signing_key[0].policy).Statement[1].Resource == aws_secretsmanager_secret.reconciler_admin.arn
    error_message = "Gateway must explicitly deny the GitLab administrator credential, even with legacy broader policies."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.home_reconciler[0].policy).Statement[0].Resource == aws_secretsmanager_secret.reconciler_admin.arn
    error_message = "The dedicated reconciler must read only its own administrator credential."
  }
  assert {
    condition     = aws_instance.gitlab.root_block_device[0].delete_on_termination == false
    error_message = "GitLab repository storage must survive instance termination."
  }
  assert {
    condition = (
      !contains(jsondecode(aws_secretsmanager_secret_policy.gitlab_root_password[0].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], "arn:aws:iam::123456789012:role/example-gateway") &&
      contains(jsondecode(aws_secretsmanager_secret_policy.gitlab_root_password[0].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], "arn:aws:iam::123456789012:role/example-operator")
    )
    error_message = "Break-glass credentials must remain limited to the GitLab host and approved operator."
  }
  assert {
    condition     = endswith(jsondecode(aws_iam_role_policy.home_reconciler[0].policy).Statement[1].Resource[1], ":parameter/adp/test/gateway/model-root-bindings")
    error_message = "The worker must read the exact model-root binding parameter used on every reconciliation pass."
  }
  assert {
    condition     = strcontains(aws_iam_role.home_reconciler[0].assume_role_policy, "system:serviceaccount:adp-gateway:gitlab-home-reconciler")
    error_message = "Only the dedicated reconciler service account may assume its role."
  }
  assert {
    condition = (
      length([for statement in jsondecode(aws_iam_role_policy.home_reconciler[0].policy).Statement : statement if contains(statement.Action, "cognito-idp:ListUsers")]) == 1 &&
      alltrue([for statement in jsondecode(aws_iam_role_policy.home_reconciler[0].policy).Statement :
        statement.Effect == "Allow" &&
        toset(statement.Action) == toset(["cognito-idp:ListUsers"]) &&
        statement.Resource == "arn:aws:cognito-idp:us-east-1:123456789012:userpool/us-east-1_TestPool"
        if anytrue([for action in statement.Action : startswith(action, "cognito-idp:") || action == "*"])
      ])
    )
    error_message = "First-time login email hydration needs only ListUsers on the gateway's exact Cognito pool, without broader Cognito reads or writes."
  }
}

run "reconciler_email_lookup_follows_deployment_pool" {
  command = plan

  variables {
    aws_region           = "eu-west-1"
    cognito_user_pool_id = "eu-west-1_AnotherPool"
  }

  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "210987654321" }
  }

  assert {
    condition = (
      [for statement in jsondecode(aws_iam_role_policy.home_reconciler[0].policy).Statement : statement.Resource
        if contains(statement.Action, "cognito-idp:ListUsers")
      ] == ["arn:aws:cognito-idp:eu-west-1:210987654321:userpool/eu-west-1_AnotherPool"]
    )
    error_message = "The reconciler must read the selected deployment's pool, never a fixed account, region, pool or wildcard."
  }
}

run "engine_reads_owner_key_but_cannot_write_or_read_admin" {
  command = apply
  variables {
    flow_engine_role_name = "adp-test-orchestration-tick-role"
  }
  override_data {
    target = data.aws_iam_role.portal_engine[0]
    values = {
      name = "adp-test-orchestration-tick-role"
      arn  = "arn:aws:iam::123456789012:role/adp-test-orchestration-tick-role"
    }
  }
  assert {
    condition     = output.release_configuration.flow_engine_role_name == "adp-test-orchestration-tick-role"
    error_message = "Canonical upgrades must retain the explicitly selected engine role through release_configuration."
  }
  assert {
    condition = (
      contains(jsondecode(aws_secretsmanager_secret_policy.gateway_signing_key[0].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], data.aws_iam_role.portal_engine[0].arn) &&
      !contains(jsondecode(aws_secretsmanager_secret_policy.gateway_signing_key[0].policy).Statement[1].Condition.ArnNotEquals["aws:PrincipalArn"], data.aws_iam_role.portal_engine[0].arn) &&
      !contains(jsondecode(aws_secretsmanager_secret_policy.reconciler_admin[0].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], data.aws_iam_role.portal_engine[0].arn)
    )
    error_message = "Only native owner key reads may include the scheduled engine; key writes and administrator access remain denied."
  }
  assert {
    condition = (
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[0].Resource == aws_secretsmanager_secret.gateway_signing_key.arn &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[1].Action[0] == "ssm:GetParameter" &&
      endswith(jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[1].Resource, "/adp/test/gitlab/url") &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[2].Effect == "Deny" &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[2].Resource == aws_secretsmanager_secret.reconciler_admin.arn &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[3].Effect == "Deny" &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[3].Action[0] == "secretsmanager:PutSecretValue"
    )
    error_message = "Engine permissions must bind exact deployment resources and explicitly deny credential mutation and administrator access."
  }
}

run "worker_cannot_be_enrolled_as_native_owner_signer" {
  command = plan
  variables {
    flow_engine_role_name = "shared-worker-role"
  }
  expect_failures = [data.aws_iam_role.portal_engine]
}

run "engine_reads_owner_key_but_cannot_write_or_read_admin" {
  command = apply
  variables {
    flow_engine_role_name = "adp-test-orchestration-tick-role"
  }
  override_data {
    target = data.aws_iam_role.portal_engine[0]
    values = {
      name = "adp-test-orchestration-tick-role"
      arn  = "arn:aws:iam::123456789012:role/adp-test-orchestration-tick-role"
    }
  }
  assert {
    condition = (
      contains(jsondecode(aws_secretsmanager_secret_policy.gateway_signing_key[0].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], data.aws_iam_role.portal_engine[0].arn) &&
      !contains(jsondecode(aws_secretsmanager_secret_policy.gateway_signing_key[0].policy).Statement[1].Condition.ArnNotEquals["aws:PrincipalArn"], data.aws_iam_role.portal_engine[0].arn) &&
      !contains(jsondecode(aws_secretsmanager_secret_policy.reconciler_admin[0].policy).Statement[0].Condition.ArnNotEquals["aws:PrincipalArn"], data.aws_iam_role.portal_engine[0].arn)
    )
    error_message = "Only native owner key reads may include the scheduled engine; key writes and administrator access remain denied."
  }
  assert {
    condition = (
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[0].Resource == aws_secretsmanager_secret.gateway_signing_key.arn &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[1].Action[0] == "ssm:GetParameter" &&
      endswith(jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[1].Resource, "/adp/test/gitlab/url") &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[2].Effect == "Deny" &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[2].Resource == aws_secretsmanager_secret.reconciler_admin.arn &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[3].Effect == "Deny" &&
      jsondecode(aws_iam_role_policy.engine_signing_key[0].policy).Statement[3].Action[0] == "secretsmanager:PutSecretValue"
    )
    error_message = "Engine permissions must bind exact deployment resources and explicitly deny credential mutation and administrator access."
  }
}

run "worker_cannot_be_enrolled_as_native_owner_signer" {
  command = plan
  variables {
    flow_engine_role_name = "shared-worker-role"
  }
  expect_failures = [data.aws_iam_role.portal_engine]
}
