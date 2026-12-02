mock_provider "external" {}
mock_provider "kubernetes" { alias = "insights_bootstrap" }
mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/other-automation-role" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::123456789012:policy/automation-policy" }
  }
  mock_resource "aws_eks_access_entry" {
    defaults = { principal_arn = "arn:aws:iam::123456789012:role/adp-test-insights-trusted-deployment" }
  }
  mock_data "aws_caller_identity" { defaults = { account_id = "123456789012" } }
  mock_data "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
}
override_data {
  target = data.aws_ssm_parameter.frontend_bucket
  values = { value = "adp-test-frontend" }
}
override_data {
  target = data.aws_ssm_parameter.frontend_cloudfront_id
  values = { value = "E1234567890" }
}
variables {
  name_prefix         = "adp-test"
  environment         = "test"
  aws_region          = "us-east-1"
  cluster_name        = "adp-test-eks-cluster"
  repository          = "example/platform"
  build_project_names = ["adp-test-superplane-executor"]
}

run "ordinary_automation_does_not_enable_insights" {
  command = plan
  assert {
    condition = (
      length(module.insights_bootstrap.deployment_role_arns) == 0 &&
      length(output.insights_workload_ceilings) == 0 &&
      length(module.insights_release_read) == 0 &&
      length(data.aws_eks_cluster.insights_bootstrap) == 0
    )
    error_message = "Default automation must not provision Insights identities or contact Kubernetes."
  }
}

run "module_role_stays_immutable_to_deployment" {
  command = apply
  override_resource {
    target = module.insights_bootstrap.aws_iam_role.insights_deployment[0]
    values = { arn = "arn:aws:iam::123456789012:role/adp-test-insights-trusted-deployment" }
  }
  variables {
    enable_insights_deployment        = true
    enable_insights_workload_ceilings = true
    insights_evidence_kms_key_arn     = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000001"
  }
  assert {
    condition = contains(one([
      for statement in jsondecode(aws_iam_role_policy.deployment_identity_management.policy).Statement : statement.Resource
      if try(statement.Sid, "") == "ImmutableAutomationAndCeilings"
    ]), output.insights_deployment_role_arn)
    error_message = "Moving the Insights role must preserve the automation identity's explicit deny on its mutation."
  }
  assert {
    condition     = toset(keys(output.insights_workload_ceilings)) == toset(["emitter", "worker-reader"])
    error_message = "Existing consumers must receive the same workload ceiling inventory."
  }
  assert {
    condition     = length(module.insights_release_read) == 0 && length(data.aws_eks_cluster.insights_bootstrap) == 1
    error_message = "Disabling prerequisite RBAC must retain its provider connection until the deployment identity is removed."
  }
}
