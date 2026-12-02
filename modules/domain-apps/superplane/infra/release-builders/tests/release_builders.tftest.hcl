mock_provider "aws" {}
variables {
  account_id           = "123456789012"
  region               = "us-east-1"
  environment          = "dev"
  dispatcher_role_name = "reviewed-build-dispatcher"
}
run "disabled" {
  command = plan
  assert {
    condition     = length(aws_codebuild_project.build) == 0 && length(aws_iam_role_policy.dispatcher) == 0
    error_message = "Disabled preparation must create neither builders nor dispatcher grants."
  }
}
run "scoped_builders" {
  command = plan
  variables { enabled = true }
  assert {
    condition     = length(aws_codebuild_project.build) == 2 && alltrue([for k, p in aws_codebuild_project.build : p.source[0].location == "adp-terraform-state-123456789012/codebuild/src/adp-dev-superplane-release-${k}/explicit-source-required.zip"])
    error_message = "Each builder must consume only its selected source prefix."
  }
  assert {
    condition     = alltrue([for k, p in aws_iam_role_policy.build : p.policy == aws_iam_policy.boundary[k].policy])
    error_message = "Each builder boundary must equal its exact identity allowlist."
  }
  assert {
    condition     = length(jsondecode(aws_iam_role_policy.build["executor"].policy).Statement) == 4 && length(jsondecode(aws_iam_role_policy.build["skypilot"].policy).Statement) == 5
    error_message = "Only SkyPilot may read its extra maintained base repository."
  }
  assert {
    condition     = alltrue([for k, r in aws_iam_role.build : jsondecode(r.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceArn"] == "arn:aws:codebuild:us-east-1:123456789012:project/adp-dev-superplane-release-${k}"])
    error_message = "Trust must bind each build role to its exact project."
  }
  assert {
    condition     = aws_iam_role_policy.dispatcher[0].role == "reviewed-build-dispatcher" && length(jsondecode(aws_iam_role_policy.dispatcher[0].policy).Statement[0].Resource) == 4
    error_message = "Dispatcher grants must cover only the two selected project/build ARN pairs."
  }
}
run "conditional_progress_read" {
  command = plan
  variables {
    enabled                   = true
    enable_paid_progress_read = true
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.paid_progress_read[0].policy).Statement[0].Action == ["s3:GetObject"] && jsondecode(aws_iam_role_policy.paid_progress_read[0].policy).Statement[0].Resource == ["arn:aws:s3:::adp-terraform-state-123456789012/superplane/releases/paid-worker/dispatch/*/child.json"]
    error_message = "Conditional write prerequisite must read only the paid progress object, with no new writes or claim access."
  }
}
