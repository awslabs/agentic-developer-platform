mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111122223333:role/mock-build" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }
}

variables {
  environment          = "dev"
  aws_region           = "us-east-1"
  account_id           = "111122223333"
  cors_allowed_origins = ["https://superplane.dev.adp.internal"]
  database_secret_name = "adp/dev/superplane/database"
  jwt_secret_name      = "adp/dev/superplane/jwt-signing-key"
}

override_data {
  target = data.aws_caller_identity.current
  values = {
    account_id = "111122223333"
  }
}

override_data {
  target = data.terraform_remote_state.platform
  values = {
    outputs = {
      eks_oidc_provider_arn          = "arn:aws:iam::111122223333:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/EXAMPLED539D4633E53DE1B716D3041E"
      eks_oidc_issuer                = "oidc.eks.us-east-1.amazonaws.com/id/EXAMPLED539D4633E53DE1B716D3041E"
      gateway_service_irsa_role_name = "adp-dev-role-gateway-service"
      codebuild_boundary_arn         = "arn:aws:iam::111122223333:policy/adp-dev-codebuild-boundary"
      security_scans_bucket_name     = "adp-dev-security-scans"
    }
  }
}

run "only_installed_actors_and_self_identity" {
  command = plan
  variables {
    api_producer_role                = { api_id = "abcdefghij", stage = "dev" }
    management_workspace_actor_roles = ["arn:aws:iam::111122223333:role/issuer", "arn:aws:iam::111122223333:role/projector"]
  }
  assert {
    condition = jsondecode(local.api_producer_policy).Statement[1] == {
      Effect = "Allow", Action = "sts:AssumeRole", Resource = ["arn:aws:iam::111122223333:role/issuer", "arn:aws:iam::111122223333:role/projector"]
    }
    error_message = "Only the installed issuer and projector may be assumed."
  }
  assert {
    condition = jsondecode(local.api_producer_policy).Statement[2] == {
      Effect = "Allow", Action = "iam:GetRole", Resource = ["arn:aws:iam::111122223333:role/adp-dev-superplane-api-producer"]
    }
    error_message = "API identity verification may read only its own role."
  }
}

run "foreign_actor_refused" {
  command = plan
  variables {
    management_workspace_actor_roles = ["arn:aws:iam::444455556666:role/issuer"]
  }
  expect_failures = [var.management_workspace_actor_roles]
}
