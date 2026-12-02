mock_provider "aws" {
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
}

variables {
  account_id         = "111122223333"
  region             = "us-east-1"
  environment        = "dev"
  installation_id    = "fixture"
  management_cluster = "management"
  namespace          = "superplane"
  workspace_clusters = { "22222222-2222-4222-8222-222222222222" = "workspace" }
}

run "no_implicit_installer_access" {
  command = plan
  module { source = "../dedicated-readers" }
  assert {
    condition     = length(aws_iam_role_policy.installer_backend) == 0 && length(aws_iam_role_policy.installer_workspace_inventory) == 0 && output.installer_backend_policy == null
    error_message = "Reader provisioning must not implicitly grant installer access."
  }
}

run "exact_owned_reader_backend" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    installer_state_access = {
      role_arn = "arn:aws:iam::111122223333:role/adp-dev-superplane-installer-fixture"
      role_id  = "AROAABCDEFGHIJKLMNOPQ"
    }
  }
  assert {
    condition     = aws_iam_role_policy.installer_backend[0].name == "SuperplaneDedicatedReaderState" && aws_iam_role_policy.installer_backend[0].role == "adp-dev-superplane-installer-fixture"
    error_message = "The imported policy must stay on its original named installer."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.installer_workspace_inventory[0].policy).Statement[0].Resource == ["arn:aws:eks:us-east-1:111122223333:cluster/workspace"] && jsondecode(aws_iam_role_policy.installer_workspace_inventory[0].policy).Statement[0].Action == "eks:DescribeCluster"
    error_message = "Installer inventory access must select only the explicit existing workspace cluster."
  }
  assert {
    condition = jsonencode(jsondecode(aws_iam_role_policy.installer_backend[0].policy).Statement) == jsonencode([
      {
        Sid      = "ReaderDefaultWorkspaceState", Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"],
        Resource = "arn:aws:s3:::adp-terraform-state-111122223333/dev/modules/superplane-dedicated-readers/terraform.tfstate"
      },
      {
        Sid       = "ReaderBackendEnumeration", Effect = "Allow", Action = "s3:ListBucket", Resource = "arn:aws:s3:::adp-terraform-state-111122223333",
        Condition = { StringLike = { "s3:prefix" = ["dev/modules/superplane-dedicated-readers/*"] } }
      },
      {
        Sid      = "ReaderBackendLockTableMetadata", Effect = "Allow", Action = "dynamodb:DescribeTable",
        Resource = "arn:aws:dynamodb:us-east-1:111122223333:table/adp-terraform-locks"
      },
      {
        Sid      = "ReaderBackendExactLockItems", Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"],
        Resource = "arn:aws:dynamodb:us-east-1:111122223333:table/adp-terraform-locks",
        Condition = {
          "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = [
            "adp-terraform-state-111122223333/dev/modules/superplane-dedicated-readers/terraform.tfstate",
            "adp-terraform-state-111122223333/dev/modules/superplane-dedicated-readers/terraform.tfstate-md5"
          ] }
          Null = { "dynamodb:LeadingKeys" = "false" }
        }
      }
    ])
    error_message = "Backend access must exclude other state objects, lock items, IAM actions and state deletion."
  }
}

run "replaced_installer_refuses" {
  command = plan
  module { source = "../dedicated-readers" }
  variables {
    installer_state_access = {
      role_arn = "arn:aws:iam::111122223333:role/adp-dev-superplane-installer-fixture"
      role_id  = "AROAQRSTUVWXYZABCDEFG"
    }
  }
  expect_failures = [aws_iam_role_policy.installer_backend, aws_iam_role_policy.installer_workspace_inventory]
}
