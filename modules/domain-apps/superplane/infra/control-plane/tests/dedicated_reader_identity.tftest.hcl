# Exercise the actual reader root through the existing offline Terraform lane.
mock_provider "aws" {
  mock_data "aws_eks_cluster" {
    defaults = {
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/fixture" }] }]
      access_config         = [{ authentication_mode = "API" }]
      certificate_authority = [{ data = "fixture-ca" }]
    }
  }
}

run "reader_group_fits_eks_limit" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    account_id         = "111122223333"
    region             = "us-east-1"
    environment        = "dev"
    installation_id    = "fixture"
    management_cluster = "management"
    namespace          = "superplane"
    workspace_clusters = {
      "22222222-2222-4222-8222-222222222222" = "workspace"
    }
  }
  assert {
    condition     = alltrue(flatten([for entry in aws_eks_access_entry.reader : [for group in entry.kubernetes_groups : length(group) <= 63]]))
    error_message = "EKS access-entry groups cannot exceed 63 characters, including the full workspace UUID."
  }
  assert {
    condition     = one(aws_eks_access_entry.reader["22222222-2222-4222-8222-222222222222"].kubernetes_groups) == "superplane:reader:22222222-2222-4222-8222-222222222222"
    error_message = "The group must match the native bootstrap delegation without truncating workspace identity."
  }
  assert {
    condition     = aws_eks_access_entry.reader["22222222-2222-4222-8222-222222222222"].region == "us-east-1"
    error_message = "Existing workspace inputs must retain their management-region default."
  }
}

run "cross_region_workspace_keeps_management_irsa" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    account_id         = "111122223333"
    region             = "us-east-1"
    environment        = "dev"
    installation_id    = "fixture"
    management_cluster = "management"
    namespace          = "superplane"
    workspace_clusters = {
      "22222222-2222-4222-8222-222222222222" = "workspace"
    }
    workspace_regions = {
      "22222222-2222-4222-8222-222222222222" = "us-west-2"
    }
  }
  assert {
    condition     = data.aws_eks_cluster.management.region == "us-east-1" && data.aws_eks_cluster.workspace["22222222-2222-4222-8222-222222222222"].region == "us-west-2" && aws_eks_access_entry.reader["22222222-2222-4222-8222-222222222222"].region == "us-west-2"
    error_message = "Only the selected workspace metadata and entry may move to its explicit region."
  }
  assert {
    condition     = jsondecode(aws_iam_role.reader.assume_role_policy).Statement[0].Condition.StringEquals["oidc.eks.us-east-1.amazonaws.com/id/fixture:sub"] == "system:serviceaccount:superplane:superplane-dedicated-readers"
    error_message = "The reader must retain the management cluster's exact ServiceAccount trust."
  }
}

run "unselected_workspace_region_refuses" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    account_id         = "111122223333"
    region             = "us-east-1"
    environment        = "dev"
    installation_id    = "fixture"
    management_cluster = "management"
    namespace          = "superplane"
    workspace_clusters = {
      "22222222-2222-4222-8222-222222222222" = "workspace"
    }
    workspace_regions = {
      "33333333-3333-4333-8333-333333333333" = "us-west-2"
    }
  }
  expect_failures = [var.workspace_regions]
}
