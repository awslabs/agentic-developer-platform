mock_provider "external" {
  mock_data "external" { defaults = { result = { verified = "true" } } }
}
mock_provider "aws" {
  mock_data "aws_caller_identity" { defaults = { account_id = "123456789012" } }
  mock_data "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
  mock_data "aws_ssm_parameter" { defaults = { value = "mock" } }
  mock_resource "aws_iam_role" { defaults = { arn = "arn:aws:iam::123456789012:role/test" } }
  mock_resource "aws_iam_policy" { defaults = { arn = "arn:aws:iam::123456789012:policy/test" } }
}

variables {
  name_prefix             = "adp-test"
  environment             = "test"
  aws_region              = "us-east-1"
  cluster_name            = "adp-test-eks-cluster"
  repository              = "aws-e/adp"
  build_project_names     = ["adp-test-gateway-build"]
  enable_tools_deployment = true
  tools_gateway_arn       = "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/adp-tools-example"
  tools_gateway_target_arns = [
    "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/adp-tools-example/target/known-target"
  ]
}

run "release_profile_is_resource_scoped" {
  command = plan
  override_data {
    target = data.aws_ssm_parameter.frontend_bucket
    values = { value = "adp-test-frontend" }
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_cloudfront_id
    values = { value = "E1234567890" }
  }
  assert {
    condition = jsondecode(aws_iam_role.tools_deployment[0].assume_role_policy).Statement[0].Condition.StringEquals == {
      "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
      "token.actions.githubusercontent.com:sub" = "repo:aws-e/adp:environment:adp-tools-deploy-test"
    }
    error_message = "Only the protected tools environment may assume this role."
  }
  assert {
    condition = alltrue([for subject in [
      "repo:aws-e/adp:ref:refs/heads/main",
      "repo:aws-e/adp:environment:adp-deploy-test",
      "repo:aws-e/adp:environment:adp-tools-deploy-prod",
    ] : jsondecode(aws_iam_role.tools_deployment[0].assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] != subject])
    error_message = "Main ref, generic deployment and other tools environments must not be trusted."
  }
  assert {
    condition = (
      toset(aws_eks_access_entry.tools_deployment[0].kubernetes_groups) == toset(["adp:tools-release-test"]) &&
      aws_eks_access_entry.tools_deployment[0].type == "STANDARD"
    )
    error_message = "Kubernetes authorization must use a dedicated RBAC group, not an EKS edit policy."
  }
  assert {
    condition = (
      length(aws_iam_role_policy.tools_deployment[0].policy) <= 10240 &&
      length(aws_iam_role_policy.tools_deployment_ceiling[0].policy) <= 10240 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Effect == "Allow" && statement.Resource == "*"]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "CallerIdentity" && toset(statement.Action) == toset(["sts:GetCallerIdentity", "ecr:GetAuthorizationToken"])]) == 1
    )
    error_message = "Only non-resource-scopable identity and ECR authentication may use Resource:*."
  }
  assert {
    condition = (
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "ReleaseState" && statement.Resource == "arn:aws:s3:::adp-terraform-state-123456789012/tools/platform/test.tfstate"]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "ReleaseStateLock" && statement.Resource == "arn:aws:s3:::adp-terraform-state-123456789012/tools/platform/test.tfstate.tflock"]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "GatewayConfiguration" && statement.Resource == var.tools_gateway_arn]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "TargetConfiguration" && toset(statement.Resource) == toset(concat([var.tools_gateway_arn], var.tools_gateway_target_arns))]) == 1
    )
    error_message = "State and AgentCore access must bind exact selected resources."
  }
  assert {
    condition = (
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "DenyIdentityMutation" && contains(statement.Action, "iam:*") && contains(statement.Action, "sts:AssumeRole")]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "DenyKeyMutation" && contains(statement.Action, "kms:PutKeyPolicy")]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "DenyOtherRepositories" && statement.NotResource == local.tools_repository]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "DenyOtherFunctions" && toset(statement.NotResource) == toset([local.tools_function, "${local.tools_function}:*", local.tools_shared_function, "${local.tools_shared_function}:*"])]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
      if statement.Sid == "DenyOtherGatewayResources" && toset(statement.NotResource) == toset(local.tools_gateway_resources)]) == 1 &&
      !contains(local.tools_actions, "iam:PutRolePolicy") &&
      !contains(local.tools_actions, "kms:PutKeyPolicy") &&
      !contains(local.tools_actions, "bedrock-agentcore:CreateGateway")
    )
    error_message = "IAM/KMS mutation and writes to other repositories/functions/gateways must remain denied."
  }
}

run "first_interceptor_release_can_create_only_its_own_alias" {
  command = plan
  override_data {
    target = data.aws_ssm_parameter.frontend_bucket
    values = { value = "adp-test-frontend" }
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_cloudfront_id
    values = { value = "E1234567890" }
  }
  assert {
    condition = (
      contains(one([for statement in jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement : statement if statement.Sid == "InterceptorCode"]).Action, "lambda:CreateAlias") &&
      toset(one([for statement in jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement : statement if statement.Sid == "InterceptorCode"]).Resource) == toset([
        "arn:aws:lambda:us-east-1:123456789012:function:adp-tools-test-interceptor",
        "arn:aws:lambda:us-east-1:123456789012:function:adp-tools-test-interceptor:*",
      ]) &&
      contains(one([for statement in jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement : statement if statement.Sid == "DenyOtherAPIs"]).NotAction, "lambda:CreateAlias")
    )
    error_message = "The first real release must be allowed to create an alias for only the designated interceptor, including through the action ceiling."
  }
  assert {
    condition = (
      one([for statement in jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement : statement if statement.Sid == "DenyOtherFunctions"]).Effect == "Deny" &&
      one([for statement in jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement : statement if statement.Sid == "DenyOtherFunctions"]).Action == "lambda:*" &&
      toset(one([for statement in jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement : statement if statement.Sid == "DenyOtherFunctions"]).NotResource) == toset([
        "arn:aws:lambda:us-east-1:123456789012:function:adp-tools-test-interceptor",
        "arn:aws:lambda:us-east-1:123456789012:function:adp-tools-test-interceptor:*",
        "arn:aws:lambda:us-east-1:123456789012:function:adp-test-shared-tools-shared",
        "arn:aws:lambda:us-east-1:123456789012:function:adp-test-shared-tools-shared:*",
      ]) &&
      contains(one([for statement in jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement : statement if statement.Sid == "DenySharedToolsWrites"]).Action, "lambda:UpdateFunctionCode") &&
      !contains(one([for statement in jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement : statement if statement.Sid == "SharedToolsRead"]).Action, "lambda:UpdateFunctionCode")
    )
    error_message = "Alias creation and all other Lambda actions on other functions must remain explicitly denied."
  }
}

run "reject_missing_gateway_selection" {
  command = plan
  variables {
    tools_gateway_arn         = ""
    tools_gateway_target_arns = []
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_bucket
    values = { value = "adp-test-frontend" }
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_cloudfront_id
    values = { value = "E1234567890" }
  }
  expect_failures = [aws_iam_role_policy.tools_deployment[0]]
}

run "reject_foreign_target" {
  command = plan
  variables {
    tools_gateway_target_arns = ["arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/other/target/known-target"]
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_bucket
    values = { value = "adp-test-frontend" }
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_cloudfront_id
    values = { value = "E1234567890" }
  }
  expect_failures = [var.tools_gateway_target_arns]
}

run "deny_foreign_resources_and_policy_mutation" {
  command = plan
  variables {
    tools_inputs_secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/test/tools/inputs-ABC123"
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_bucket
    values = { value = "adp-test-frontend" }
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_cloudfront_id
    values = { value = "E1234567890" }
  }
  assert {
    condition = (
      length(aws_iam_role_policy.tools_deployment[0].policy) <= 10240 &&
      length(aws_iam_role_policy.tools_deployment_ceiling[0].policy) <= 10240 &&
      alltrue([for action in ["iam:CreateRole", "iam:PutRolePolicy", "iam:UpdateAssumeRolePolicy", "iam:PassRole", "sts:AssumeRole", "kms:PutKeyPolicy", "kms:CreateKey"] :
        !contains(local.tools_actions, action)
      ]) &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyIdentityMutation" && statement.Effect == "Deny" && contains(statement.Action, "iam:*")
      ]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyKeyMutation" && statement.Effect == "Deny" && contains(statement.Action, "kms:PutKeyPolicy")
      ]) == 1
    )
    error_message = "IAM mutation, chaining and KMS policy changes must be explicitly denied."
  }
  assert {
    condition = (
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyOtherRepositories" && statement.Effect == "Deny" && statement.NotResource != "arn:aws:ecr:us-east-1:123456789012:repository/other"
      ]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyOtherFunctions" && statement.Effect == "Deny" && !contains(statement.NotResource, "arn:aws:lambda:us-east-1:123456789012:function:other")
      ]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyOtherGatewayResources" && statement.Effect == "Deny" && !contains(statement.NotResource, "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/other")
      ]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyOtherStateAndSources" && statement.Effect == "Deny" && !contains(statement.NotResource, "arn:aws:s3:::adp-terraform-state-123456789012/tools/bootstrap/test.tfstate")
      ]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyOtherSecrets" && statement.Effect == "Deny" && statement.NotResource == var.tools_inputs_secret_arn
      ]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyReleaseStateDeletion" && statement.Effect == "Deny" && statement.Resource == local.tools_state_object
      ]) == 1 &&
      length([for statement in concat(jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement, jsondecode(aws_iam_role_policy.tools_deployment_ceiling[0].policy).Statement) : statement
        if statement.Sid == "DenyGatewayAndTargetDeletion" && statement.Effect == "Deny" && contains(statement.Action, "bedrock-agentcore:DeleteGateway")
      ]) == 1
    )
    error_message = "Other repositories, functions, gateways, bootstrap state and secrets must be denied."
  }
}

run "tools_deployment_is_absent_by_default" {
  command = plan
  variables {
    enable_tools_deployment   = false
    tools_gateway_arn         = ""
    tools_gateway_target_arns = []
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_bucket
    values = { value = "adp-test-frontend" }
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_cloudfront_id
    values = { value = "E1234567890" }
  }
  assert {
    condition     = length(aws_iam_role.tools_deployment) == 0 && length(aws_iam_role_policy.tools_deployment_ceiling) == 0 && length(aws_eks_access_entry.tools_deployment) == 0 && output.tools_deployment_role_arn == null
    error_message = "The tools deployment profile must remain opt-in."
  }
}
