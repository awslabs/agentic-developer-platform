mock_provider "aws" {
  mock_data "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
}

variables {
  account_id  = "123456789012"
  aws_region  = "us-west-2"
  environment = "test"
  repository  = "example/platform"
}

run "no_implicit_backend_or_input_access" {
  command = plan
  assert {
    condition     = length(aws_iam_role_policy.registration_state) == 0 && length(aws_iam_role_policy.registration_inputs) == 0
    error_message = "Identity setup must not imply state or artifact access."
  }
}

run "only_original_state_and_lock_rows" {
  command = plan
  variables { registration_state_access = true }
  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.registration_state[0].policy).Statement) == 5 &&
      jsondecode(aws_iam_role_policy.registration_state[0].policy).Statement[3] == {
        Sid      = "DescribeExistingLockTable", Effect = "Allow", Action = "dynamodb:DescribeTable"
        Resource = "arn:aws:dynamodb:us-west-2:123456789012:table/adp-terraform-locks"
      } &&
      !strcontains(aws_iam_role_policy.registration_state[0].policy, ".tflock")
    )
    error_message = "Legacy DynamoDB configurations must retain their exact existing lock-table scope with no S3 lockfile grant."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.registration_state[0].policy).Statement[1].Resource == [
      "arn:aws:s3:::adp-terraform-state-123456789012/test/modules/gitlab/terraform.tfstate",
      "arn:aws:s3:::adp-terraform-state-123456789012/test/platform/terraform.tfstate",
    ]
    error_message = "Read only the GitLab state and its platform remote-state dependency."
  }
  assert {
    condition = (
      jsondecode(aws_iam_role_policy.registration_state[0].policy).Statement[2].Resource == "arn:aws:s3:::adp-terraform-state-123456789012/test/modules/gitlab/terraform.tfstate" &&
      !strcontains(aws_iam_role_policy.registration_state[0].policy, "s3:DeleteObject") &&
      !strcontains(aws_iam_role_policy.registration_state[0].policy, "gitlab-deployment/")
    )
    error_message = "Never permit deletion, platform-state writes or access to the policy-ownership backend."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.registration_state[0].policy).Statement[4].Condition == {
      "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = [
        "adp-terraform-state-123456789012/test/modules/gitlab/terraform.tfstate",
        "adp-terraform-state-123456789012/test/modules/gitlab/terraform.tfstate-md5",
      ] }
      Null = { "dynamodb:LeadingKeys" = "false" }
    }
    error_message = "Lock-table access must require only the two GitLab lock/checksum rows."
  }
}

run "s3_lockfile_mode_grants_no_access_implicitly" {
  command = plan
  variables { registration_state_locking_mode = "s3" }
  assert {
    condition     = length(aws_iam_role_policy.registration_state) == 0
    error_message = "Selecting a lock mode must not enable registration-state permissions."
  }
}

run "s3_lockfile_only_for_original_gitlab_state" {
  command = plan
  variables {
    registration_state_access       = true
    registration_state_locking_mode = "s3"
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.registration_state[0].policy).Statement == [
      {
        Sid      = "DiscoverOriginalBackend", Effect = "Allow", Action = "s3:ListBucket"
        Resource = "arn:aws:s3:::adp-terraform-state-123456789012"
        Condition = { StringEquals = { "s3:prefix" = [
          "test/modules/gitlab/terraform.tfstate", "env:/",
        ] } }
      },
      {
        Sid = "ReadOriginalStates", Effect = "Allow", Action = "s3:GetObject"
        Resource = [
          "arn:aws:s3:::adp-terraform-state-123456789012/test/modules/gitlab/terraform.tfstate",
          "arn:aws:s3:::adp-terraform-state-123456789012/test/platform/terraform.tfstate",
        ]
      },
      {
        Sid      = "WriteOnlyGitlabState", Effect = "Allow", Action = "s3:PutObject"
        Resource = "arn:aws:s3:::adp-terraform-state-123456789012/test/modules/gitlab/terraform.tfstate"
      },
      {
        Sid      = "UseOnlyGitlabLockfile", Effect = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "arn:aws:s3:::adp-terraform-state-123456789012/test/modules/gitlab/terraform.tfstate.tflock"
      },
    ]
    error_message = "S3 mode must grant lock Get/Put/Delete only on the exact .tflock object, never state deletion, broader S3 access or DynamoDB permissions."
  }
}

run "reject_unlocked_registration" {
  command = plan
  variables {
    registration_state_access       = true
    registration_state_locking_mode = "none"
  }
  expect_failures = [var.registration_state_locking_mode]
}

run "reject_mixed_lock_mode" {
  command = plan
  variables { registration_state_locking_mode = "dynamodb+s3" }
  expect_failures = [var.registration_state_locking_mode]
}

run "version_bound_inputs" {
  command = plan
  variables {
    registration_input_versions = {
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("plan")}/tfplan"                = "plan-version"
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("vars")}/variables.tfvars.json" = "vars-version"
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("root")}/approved-root.pem"     = "root-version"
    }
  }
  assert {
    condition = alltrue([for statement in jsondecode(aws_iam_role_policy.registration_inputs[0].policy).Statement :
      statement.Action == "s3:GetObjectVersion" && statement.Condition.StringEquals["s3:VersionId"] == var.registration_input_versions[statement.Resource]
    ])
    error_message = "Each input must bind its own exact object version, with no unversioned or write access."
  }
}

run "reject_unversioned_input" {
  command = plan
  variables {
    registration_input_versions = {
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("plan")}/tfplan"                = "null"
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("vars")}/variables.tfvars.json" = "vars-version"
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("root")}/approved-root.pem"     = "root-version"
    }
  }
  expect_failures = [var.registration_input_versions]
}

run "reject_three_plans_without_root_or_vars" {
  command = plan
  variables {
    registration_input_versions = {
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("one")}/tfplan"   = "one"
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("two")}/tfplan"   = "two"
      "arn:aws:s3:::adp-test-deployment-evidence-123456789012/gitlab-registration/inputs/${sha256("three")}/tfplan" = "three"
    }
  }
  expect_failures = [var.registration_input_versions]
}
