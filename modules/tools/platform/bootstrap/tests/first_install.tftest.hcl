mock_provider "aws" {
  mock_resource "aws_iam_role" { defaults = { arn = "arn:aws:iam::123456789012:role/test" } }
  mock_resource "aws_kms_key" { defaults = { arn = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000001" } }
  mock_data "aws_iam_role" {
    defaults = {
      id                 = "adp-dev-role-tools-facade"
      arn                = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
      name               = "adp-dev-role-tools-facade"
      assume_role_policy = <<-JSON
        {"Version":"2012-10-17","Statement":[{
          "Effect":"Allow","Action":"sts:AssumeRoleWithWebIdentity",
          "Principal":{"Federated":"arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/00000000000000000000000000000000"},
          "Condition":{"StringEquals":{
            "oidc.eks.us-east-1.amazonaws.com/id/00000000000000000000000000000000:aud":"sts.amazonaws.com",
            "oidc.eks.us-east-1.amazonaws.com/id/00000000000000000000000000000000:sub":"system:serviceaccount:adp-gateway:tools-facade"
          }}
        }]}
      JSON
    }
  }
}
mock_provider "archive" {}

variables {
  aws_account_id                     = "123456789012"
  tools_facade_role_arn              = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
  eks_oidc_provider_arn              = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/00000000000000000000000000000000"
  gateway_internal_api_execution_arn = "arn:aws:execute-api:us-east-1:123456789012:fixtureapi/dev"
  create_facade_role                 = false
  enable_interceptor                 = true
}

run "first_foundation_reuses_core_identity_without_gateway_authority" {
  command = apply
  assert {
    condition = (
      length(aws_iam_role.facade) == 0 &&
      data.aws_iam_role.facade[0].arn == var.tools_facade_role_arn &&
      aws_iam_role_policy.facade[0].role == "adp-dev-role-tools-facade" &&
      output.facade_role_arn == var.tools_facade_role_arn &&
      length(aws_kms_key.assertion) == 1 &&
      length(aws_kms_key.reconciler) == 1 &&
      length(aws_lambda_function.interceptor) == 1 &&
      alltrue([for statement in jsondecode(aws_iam_role_policy.facade[0].policy).Statement : statement.Sid != "InvokeToolsGateway"])
    )
    error_message = "A new tools foundation must reuse the core role and prepare keys/interceptor without inventing gateway invoke authority."
  }
}

run "later_gateway_binding_adds_only_exact_invoke_authority" {
  command = apply
  variables { gateway_arn = "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/adp-tools-example" }
  assert {
    condition = (
      length(aws_iam_role.facade) == 0 &&
      [for statement in jsondecode(aws_iam_role_policy.facade[0].policy).Statement : statement.Resource if statement.Sid == "InvokeToolsGateway"] == [var.gateway_arn]
    )
    error_message = "The later bootstrap plan must grant invocation only on the actual gateway, retaining the original role owner."
  }
}

run "unknown_gateway_is_not_a_placeholder" {
  command = plan
  variables { gateway_arn = "unknown" }
  expect_failures = [var.gateway_arn]
}

run "wildcard_gateway_is_not_a_first_install_shortcut" {
  command = plan
  variables { gateway_arn = "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/*" }
  expect_failures = [var.gateway_arn]
}

run "another_region_gateway_is_refused" {
  command = plan
  variables { gateway_arn = "arn:aws:bedrock-agentcore:us-west-2:123456789012:gateway/adp-tools-example" }
  expect_failures = [var.gateway_arn]
}

run "retained_role_from_another_account_is_refused" {
  command = plan
  override_data {
    target = data.aws_iam_role.facade[0]
    values = { arn = "arn:aws:iam::000000000000:role/adp-dev-role-tools-facade" }
  }
  expect_failures = [data.aws_iam_role.facade]
}

run "retained_role_with_other_trust_is_refused" {
  command = plan
  override_data {
    target = data.aws_iam_role.facade[0]
    values = { assume_role_policy = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  expect_failures = [data.aws_iam_role.facade]
}
