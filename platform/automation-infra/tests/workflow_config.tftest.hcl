mock_provider "external" {}
mock_provider "aws" {
  mock_resource "aws_iam_policy" { defaults = { arn = "arn:aws:iam::123456789012:policy/example-policy" } }
  mock_data "aws_caller_identity" { defaults = { account_id = "123456789012" } }
  mock_data "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
}
override_data {
  target = data.aws_ssm_parameter.frontend_bucket
  values = { value = "example-frontend" }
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
run "configuration_is_opt_in" {
  command = plan
  assert {
    condition     = length(module.superplane_workflow_config.parameters) == 0 && length(aws_ssm_parameter.checks_workflow_config) == 0
    error_message = "An unselected configuration migration must add nothing."
  }
}
run "configuration_and_reads_are_exact" {
  command = apply
  variables {
    superplane_workflow_values = {
      superplane-build  = { ADP_STATE_BUCKET = "example-state-bucket" }
      superplane-deploy = { SUPERPLANE_DEV_INSTALL_ENV_S3_URI = "s3://example-state-bucket/environment.yaml" }
    }
    checks_workflow_values = {}
  }
  assert {
    condition     = module.superplane_workflow_config.parameters["superplane-build"] == "/adp/test/superplane/workflow-config/superplane-build"
    error_message = "The app must own a stable account-local parameter."
  }
  assert {
    condition     = jsondecode(aws_ssm_parameter.checks_workflow_config[0].value).role_arn == "arn:aws:iam::123456789012:role/adp-test-trusted-checks"
    error_message = "Settings must preserve the original checks identity."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.checks_workflow_config_read[0].policy).Statement[0].Action == ["ssm:GetParameter"] && jsondecode(aws_iam_role_policy.checks_workflow_config_read[0].policy).Statement[0].Resource == aws_ssm_parameter.checks_workflow_config[0].arn
    error_message = "Checks can read exactly their own parameter; no writes or wildcard reads."
  }
}
