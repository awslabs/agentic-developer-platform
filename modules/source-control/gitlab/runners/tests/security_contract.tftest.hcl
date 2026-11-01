mock_provider "aws" {}

override_data {
  target = data.terraform_remote_state.platform
  values = {
    outputs = {
      eks_cluster_name = "example-cluster"
    }
  }
}

override_data {
  target = data.aws_ssm_parameter.runner_url
  values = {
    value = "https://gitlab.example.test/gitlab"
  }
}

override_data {
  target = data.aws_ssm_parameter.ca_secret_arn
  values = {
    value = "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/test/gitlab/ca-chain-Ab12Cd"
  }
}

variables {
  environment         = "test"
  aws_region          = "us-east-1"
  gitlab_private_zone = "example.test"
  platform_state = {
    bucket = "example-state"
    key    = "test/platform/terraform.tfstate"
    region = "us-east-1"
  }
  groups = {
    "42" = {
      tenant_id        = "tenant-example"
      path             = "tenant-${substr(sha256("tenant-example"), 0, 24)}"
      tags             = ["adp-group-42", "test-ci"]
      access_level     = "ref_protected"
      token_secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/test/gitlab-runner/42-Ab12Cd"
    }
  }
}

run "verified_group_binding" {
  command = plan

  assert {
    condition     = local.group_bindings["42"].manager_namespace == "gitlab-runner-42" && local.group_bindings["42"].job_namespace == "gitlab-jobs-42" && local.group_bindings["42"].token_secret_arn == var.groups["42"].token_secret_arn
    error_message = "Group identity must remain bound to its own manager, job namespace and reference-only token."
  }

  assert {
    condition     = data.terraform_remote_state.platform.config.key == "test/platform/terraform.tfstate" && data.aws_ssm_parameter.runner_url.name == "/adp/test/gitlab/runner-url" && data.aws_ssm_parameter.ca_secret_arn.name == "/adp/test/gitlab/ca-chain-secret-arn"
    error_message = "Discovery must only read platform state and private S1 metadata."
  }
}

run "reject_other_group_tag" {
  command = plan
  variables {
    groups = {
      "42" = merge(var.groups["42"], { tags = ["adp-group-42", "adp-group-43"] })
    }
  }
  expect_failures = [var.groups]
}

run "reject_wrong_tenant_path" {
  command = plan
  variables {
    groups = {
      "42" = merge(var.groups["42"], { path = "tenant-other" })
    }
  }
  expect_failures = [var.groups]
}

run "reject_other_group_secret" {
  command = plan
  variables {
    groups = {
      "42" = merge(var.groups["42"], { token_secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/test/gitlab-runner/43-Ab12Cd" })
    }
  }
  expect_failures = [var.groups]
}

run "reject_unprotected_policy" {
  command = plan
  variables {
    groups = {
      "42" = merge(var.groups["42"], { access_level = "instance_type" })
    }
  }
  expect_failures = [var.groups]
}

run "reject_noncanonical_group_id" {
  command = plan
  variables {
    groups = {
      "042" = merge(var.groups["42"], { tags = ["adp-group-042"], token_secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/test/gitlab-runner/042-Ab12Cd" })
    }
  }
  expect_failures = [var.groups]
}

run "reject_public_runner_url" {
  command = plan
  override_data {
    target = data.aws_ssm_parameter.runner_url
    values = { value = "https://gitlab.outside.test/gitlab" }
  }
  expect_failures = [terraform_data.discovery]
}

run "reject_missing_ca_reference" {
  command = plan
  override_data {
    target = data.aws_ssm_parameter.ca_secret_arn
    values = { value = "" }
  }
  expect_failures = [terraform_data.discovery]
}

run "reject_wrong_ca_secret" {
  command = plan
  override_data {
    target = data.aws_ssm_parameter.ca_secret_arn
    values = { value = "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/test/gitlab/another-Ab12Cd" }
  }
  expect_failures = [terraform_data.discovery]
}

run "reject_other_platform_state" {
  command = plan
  variables {
    platform_state = {
      bucket = "example-state"
      key    = "test/modules/gitlab/terraform.tfstate"
      region = "us-east-1"
    }
  }
  expect_failures = [var.platform_state]
}
