mock_provider "aws" {
  override_during = plan
  mock_data "aws_eks_cluster" {
    defaults = {
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/fixture" }] }]
      access_config         = [{ authentication_mode = "API" }]
      certificate_authority = [{ data = "fixture-ca" }]
    }
  }
  mock_data "aws_iam_role" {
    defaults = {
      arn       = "arn:aws:iam::111122223333:role/adp-dev-superplane-installer-fixture"
      name      = "adp-dev-superplane-installer-fixture"
      unique_id = "AROAABCDEFGHIJKLMNOPQ"
    }
  }
  mock_data "aws_secretsmanager_secret" {
    defaults = {
      arn  = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/observation-ABC123"
      tags = { SuperplaneInstallation = "fixture" }
    }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/dedicated-reader-auth-ABC123" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111122223333:role/adp-dev-spr-fixture" }
  }
  mock_resource "aws_eks_access_entry" {
    defaults = { access_entry_arn = "arn:aws:eks:us-west-2:111122223333:access-entry/workspace/role/111122223333/adp-dev-spr-fixture/real-entry" }
  }
}

variables {
  account_id         = "111122223333"
  region             = "us-east-1"
  environment        = "dev"
  installation_id    = "fixture"
  management_cluster = "management"
  namespace          = "superplane"
  workspace_clusters = { "22222222-2222-4222-8222-222222222222" = "workspace" }
  workspace_regions  = { "22222222-2222-4222-8222-222222222222" = "us-west-2" }
  installer_state_access = {
    role_arn = "arn:aws:iam::111122223333:role/adp-dev-superplane-installer-fixture"
    role_id  = "AROAABCDEFGHIJKLMNOPQ"
  }
}

run "material_access_is_opt_in" {
  command = plan
  module { source = "../dedicated-readers" }
  assert {
    condition     = length(aws_iam_role_policy.installer_reader_material) == 0 && length(data.aws_secretsmanager_secret.reader_observation_source) == 0
    error_message = "Existing reader plans must gain no implicit material access or new source reads."
  }
}

run "exact_material_and_metadata_only" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    installer_reader_material_access = {
      reader_auth_secret_arn   = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/dedicated-reader-auth-ABC123"
      observation_secret_arn   = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/observation-ABC123"
      reader_access_entry_arns = { "22222222-2222-4222-8222-222222222222" = "arn:aws:eks:us-west-2:111122223333:access-entry/workspace/role/111122223333/adp-dev-spr-fixture/real-entry" }
    }
  }
  assert {
    condition     = aws_iam_role_policy.installer_reader_material[0].role == "adp-dev-superplane-installer-fixture" && aws_iam_role_policy.installer_reader_material[0].name == "SuperplaneDedicatedReaderMaterial"
    error_message = "Only the original installer's exact policy may be reconciled."
  }
  assert {
    condition = jsonencode(jsondecode(aws_iam_role_policy.installer_reader_material[0].policy).Statement) == jsonencode([
      { Sid = "ReaderRoleMetadata", Effect = "Allow", Action = ["iam:GetRole", "iam:ListRolePolicies", "iam:GetRolePolicy", "iam:ListAttachedRolePolicies", "iam:ListRoleTags"], Resource = "arn:aws:iam::111122223333:role/adp-dev-spr-fixture" },
      { Sid = "ReaderEntryMetadata", Effect = "Allow", Action = ["eks:DescribeAccessEntry", "eks:ListAssociatedAccessPolicies"], Resource = ["arn:aws:eks:us-west-2:111122223333:access-entry/workspace/role/111122223333/adp-dev-spr-fixture/real-entry"] },
      { Sid = "ReaderAuthMaterial", Effect = "Allow", Action = ["secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy", "secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue"], Resource = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/dedicated-reader-auth-ABC123" },
      { Sid = "OriginalObservationMaterial", Effect = "Allow", Action = ["secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy", "secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecretVersionStage"], Resource = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/observation-ABC123" }
    ])
    error_message = "Material access must exclude IAM writes, Secret metadata changes/deletion, Kubernetes mutation and unrelated resources."
  }
}

run "replaced_reader_auth_refuses" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    installer_reader_material_access = {
      reader_auth_secret_arn   = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/dedicated-reader-auth-OTHER1"
      observation_secret_arn   = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/observation-ABC123"
      reader_access_entry_arns = { "22222222-2222-4222-8222-222222222222" = "arn:aws:eks:us-west-2:111122223333:access-entry/workspace/role/111122223333/adp-dev-spr-fixture/real-entry" }
    }
  }
  expect_failures = [aws_iam_role_policy.installer_reader_material]
}

run "replaced_reader_entry_refuses" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    installer_reader_material_access = {
      reader_auth_secret_arn   = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/dedicated-reader-auth-ABC123"
      observation_secret_arn   = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/observation-ABC123"
      reader_access_entry_arns = { "22222222-2222-4222-8222-222222222222" = "arn:aws:eks:us-west-2:111122223333:access-entry/workspace/role/111122223333/adp-dev-spr-fixture/replaced" }
    }
  }
  expect_failures = [aws_iam_role_policy.installer_reader_material]
}

run "unselected_secret_name_refuses" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    installer_reader_material_access = {
      reader_auth_secret_arn   = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/other-auth-ABC123"
      observation_secret_arn   = "arn:aws:secretsmanager:us-east-1:111122223333:secret:adp/dev/superplane/observation-ABC123"
      reader_access_entry_arns = { "22222222-2222-4222-8222-222222222222" = "arn:aws:eks:us-west-2:111122223333:access-entry/workspace/role/111122223333/adp-dev-spr-fixture/real-entry" }
    }
  }
  expect_failures = [var.installer_reader_material_access]
}
