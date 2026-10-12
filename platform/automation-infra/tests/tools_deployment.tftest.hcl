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
}

run "tools_deployment_profile_is_bounded" {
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
    error_message = "Tools deployment trust must name only its own environment."
  }
  assert {
    condition     = aws_eks_access_policy_association.tools_deployment[0].access_scope[0].type == "namespace" && toset(aws_eks_access_policy_association.tools_deployment[0].access_scope[0].namespaces) == toset(["adp-gateway"])
    error_message = "Tools deployment must not get cluster-wide Kubernetes access."
  }
  assert {
    condition     = endswith(aws_eks_access_policy_association.tools_deployment[0].policy_arn, "AmazonEKSEditPolicy")
    error_message = "Tools deployment edits namespaced workloads; it is not a namespace administrator."
  }
  assert {
    condition = length([for statement in jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement : statement
      if statement.Sid == "DenyOtherRoles" && statement.Effect == "Deny" && statement.Action == "iam:*"
      && toset(statement.NotResource) == toset([
        "arn:aws:iam::123456789012:role/adp-tools-test-gateway",
        "arn:aws:iam::123456789012:role/adp-tools-test-interceptor",
        "arn:aws:iam::123456789012:role/adp-test-role-tools-facade",
        "arn:aws:iam::123456789012:role/adp-tools-test-facade-build",
      ])
    ]) == 1
    error_message = "Tools deployment may manage only the four tools workload roles."
  }
  assert {
    condition = length([for statement in jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement : statement
    if statement.Sid == "DenyKeyDestruction" && statement.Effect == "Deny"]) == 1
    error_message = "Tools deployment must never be able to destroy a KMS key."
  }
  assert {
    condition = length([for statement in jsondecode(aws_iam_role_policy.tools_deployment[0].policy).Statement : statement
    if statement.Sid == "DenyOtherAPIs" && statement.Effect == "Deny"]) == 1
    error_message = "Tools deployment needs a finite API ceiling."
  }
  assert {
    condition     = !contains(local.tools_actions, "iam:DeleteRole") && !contains(local.tools_actions, "sts:AssumeRole") && !contains(local.tools_actions, "bedrock-agentcore:DeleteGateway")
    error_message = "Tools deployment must not delete roles, chain roles or delete gateways."
  }
}

run "tools_deployment_is_absent_by_default" {
  command = plan
  variables { enable_tools_deployment = false }
  override_data {
    target = data.aws_ssm_parameter.frontend_bucket
    values = { value = "adp-test-frontend" }
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_cloudfront_id
    values = { value = "E1234567890" }
  }
  assert {
    condition     = length(aws_iam_role.tools_deployment) == 0 && output.tools_deployment_role_arn == null
    error_message = "The tools deployment profile is opt-in."
  }
}
