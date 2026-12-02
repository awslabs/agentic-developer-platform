mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "111122223333", arn = "arn:aws:iam::111122223333:user/fixture" }
  }
}
mock_provider "kubernetes" {}
mock_provider "tls" {}
mock_provider "time" {}
variables {
  environment  = "test"
  state_bucket = "fixture-private-state"
}

run "core_has_no_cross_account_allow" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  assert {
    condition = (
      length(jsondecode(aws_s3_bucket_policy.terraform_state_cross_account.policy).Statement) == 1 &&
      jsondecode(aws_s3_bucket_policy.terraform_state_cross_account.policy).Statement[0].Effect == "Deny" &&
      jsondecode(aws_s3_bucket_policy.terraform_state_cross_account.policy).Statement[0].Condition.Bool["aws:SecureTransport"] == "false"
    )
    error_message = "Core installation must require TLS and grant no cross-account state access."
  }
}

run "explicit_roles_and_workspaces" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      alpha = { role_arn = "arn:aws:iam::444455556666:role/ADP-Agent-alpha", org_id = "org-alpha", workspace_id = "workspace-alpha" }
      beta  = { role_arn = "arn:aws:iam::777788889999:role/reviewed/ADP-Agent-beta", org_id = "org-beta", workspace_id = "workspace-beta" }
    }
  }
  assert {
    condition     = length(jsondecode(aws_s3_bucket_policy.terraform_state_cross_account.policy).Statement) == 7
    error_message = "Each explicit grant must retain its own principal and state scope."
  }
}

run "reject_wildcard_account" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      invalid = { role_arn = "arn:aws:iam::*:role/ADP-Agent-test", org_id = "org", workspace_id = "workspace" }
    }
  }
  expect_failures = [var.superplane_workspace_state_grants]
}

run "reject_wildcard_role" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      invalid = { role_arn = "arn:aws:iam::444455556666:role/ADP-Agent-*", org_id = "org", workspace_id = "workspace" }
    }
  }
  expect_failures = [var.superplane_workspace_state_grants]
}

run "reject_question_mark_role" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      invalid = { role_arn = "arn:aws:iam::444455556666:role/ADP-Agent-?", org_id = "org", workspace_id = "workspace" }
    }
  }
  expect_failures = [var.superplane_workspace_state_grants]
}

run "reject_session_principal" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      invalid = { role_arn = "arn:aws:sts::444455556666:assumed-role/ADP-Agent-test/session", org_id = "org", workspace_id = "workspace" }
    }
  }
  expect_failures = [var.superplane_workspace_state_grants]
}

run "reject_user_principal" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      invalid = { role_arn = "arn:aws:iam::444455556666:user/test", org_id = "org", workspace_id = "workspace" }
    }
  }
  expect_failures = [var.superplane_workspace_state_grants]
}

run "reject_wildcard_org" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      invalid = { role_arn = "arn:aws:iam::444455556666:role/ADP-Agent-test", org_id = "*", workspace_id = "workspace" }
    }
  }
  expect_failures = [var.superplane_workspace_state_grants]
}

run "reject_wildcard_workspace" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      invalid = { role_arn = "arn:aws:iam::444455556666:role/ADP-Agent-test", org_id = "org", workspace_id = "*" }
    }
  }
  expect_failures = [var.superplane_workspace_state_grants]
}

run "reject_prefix_escape" {
  command = plan
  plan_options { target = [aws_s3_bucket_policy.terraform_state_cross_account] }
  variables {
    superplane_workspace_state_grants = {
      invalid = { role_arn = "arn:aws:iam::444455556666:role/ADP-Agent-test", org_id = "org", workspace_id = "../another" }
    }
  }
  expect_failures = [var.superplane_workspace_state_grants]
}
