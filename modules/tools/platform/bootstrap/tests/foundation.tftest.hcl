mock_provider "aws" {
  mock_resource "aws_iam_role" { defaults = { arn = "arn:aws:iam::123456789012:role/test" } }
  mock_resource "aws_ecr_repository" { defaults = { arn = "arn:aws:ecr:us-east-1:123456789012:repository/adp-tools-facade" } }
  mock_resource "aws_kms_key" { defaults = { arn = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000001" } }
}

variables {
  aws_account_id        = "123456789012"
  tools_facade_role_arn = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
  gateway_arn           = "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/adp-tools-example"
}

run "bootstrap_owns_foundation" {
  command = plan
  assert {
    condition = (
      aws_ecr_repository.facade.name == "adp-tools-facade" &&
      aws_ecr_repository.facade.image_tag_mutability == "IMMUTABLE" &&
      aws_dynamodb_table.executions.point_in_time_recovery[0].enabled &&
      aws_dynamodb_table.executions.ttl[0].attribute_name == "retention_ttl" &&
      aws_kms_key.gateway.enable_key_rotation &&
      aws_iam_role.gateway.name == "adp-tools-dev-gateway" &&
      jsondecode(aws_iam_role.gateway.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == var.aws_account_id
    )
    error_message = "IAM, KMS, ECR and durable state belong to reviewed bootstrap."
  }
}

run "reject_wrong_gateway_reference" {
  command = plan
  variables { gateway_arn = "arn:aws:bedrock-agentcore:us-east-1:999999999999:gateway/adp-tools-example" }
  expect_failures = [var.gateway_arn]
}
run "facade_build_has_exact_repository" {
  command = apply
  variables {
    eks_oidc_provider_arn = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/A298CB7090905D7235ACFF04EC05F630"
    state_bucket          = "adp-test-state"
  }
  assert {
    condition = (
      aws_iam_role.facade[0].name == "adp-dev-role-tools-facade" &&
      jsondecode(aws_iam_role_policy.facade[0].policy).Statement[0].Resource == var.gateway_arn &&
      jsondecode(aws_iam_role_policy.facade_build[0].policy).Statement[3].Resource == aws_ecr_repository.facade.arn &&
      aws_codebuild_project.facade_build[0].name == "adp-tools-dev-facade-build"
    )
    error_message = "Bootstrap pre-creates only the named façade identity and build project."
  }
}
