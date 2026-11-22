mock_provider "external" {}
mock_provider "aws" {
  mock_data "aws_caller_identity" { defaults = { account_id = "123456789012" } }
  mock_data "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
}
override_data {
  target = data.aws_ssm_parameter.frontend_bucket
  values = { value = "adp-test-frontend" }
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

run "insights_is_optional" {
  command = plan
  assert {
    condition     = length(aws_iam_role.insights_deployment) == 0 && length(aws_eks_access_entry.insights_deployment) == 0
    error_message = "Ordinary platform deployments must not add Insights authority."
  }
}

run "insights_deployment_is_scoped" {
  command = plan
  variables {
    enable_insights_deployment    = true
    insights_evidence_kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000001"
  }
  assert {
    condition = jsondecode(aws_iam_role.insights_deployment[0].assume_role_policy).Statement[0].Condition.StringEquals == {
      "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
      "token.actions.githubusercontent.com:sub" = "repo:example/platform:environment:adp-insights-deploy-test"
    }
    error_message = "Only the selected repository and protected Insights environment may assume this role."
  }
  assert {
    condition = (
      aws_eks_access_policy_association.insights_deployment[0].cluster_name == "adp-test-eks-cluster" &&
      aws_eks_access_policy_association.insights_deployment[0].access_scope[0].type == "namespace" &&
      toset(aws_eks_access_policy_association.insights_deployment[0].access_scope[0].namespaces) == toset(["adp-insights"])
    )
    error_message = "Insights deployment may manage only its own namespace."
  }
  assert {
    condition = alltrue(flatten([for statement in jsondecode(aws_iam_role_policy.insights_deployment[0].policy).Statement : [
      for action in flatten([statement.Action]) :
      !startswith(action, "iam:") || startswith(action, "iam:Get") || startswith(action, "iam:List")
    ]]))
    error_message = "The deployment role must not bypass operator-owned workload IAM admission."
  }
  assert {
    condition = toset(one([for statement in jsondecode(aws_iam_role_policy.insights_deployment[0].policy).Statement :
      statement if try(statement.Sid, "") == "InsightsStateLock"
      ]).Condition["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]) == toset([
      "adp-terraform-state-123456789012/test/modules/insights/terraform.tfstate",
      "adp-terraform-state-123456789012/test/modules/insights/terraform.tfstate-md5",
    ])
    error_message = "Lock operations must not affect another module's Terraform state."
  }
  assert {
    condition = alltrue(flatten([for statement in jsondecode(aws_iam_role_policy.insights_deployment[0].policy).Statement : [
      for action in flatten([statement.Action]) :
      !contains(["kms:CreateKey", "kms:PutKeyPolicy", "kms:TagResource", "kms:UntagResource", "kms:UpdateAlias", "kms:ScheduleKeyDeletion"], action)
    ]]))
    error_message = "Key creation, policies, tags and deletion must remain operator-owned."
  }
  assert {
    condition = one([for statement in jsondecode(aws_iam_role_policy.insights_deployment[0].policy).Statement :
      statement if try(statement.Sid, "") == "ExistingInsightsEvidenceKey"
    ]).Resource == var.insights_evidence_kms_key_arn
    error_message = "Key operations must be bound to the operator-verified key ARN."
  }
  assert {
    condition = toset(one([for statement in jsondecode(aws_iam_role_policy.insights_deployment[0].policy).Statement :
      statement if try(statement.Sid, "") == "CreateInsightsEvidenceAlias"
      ]).Resource) == toset([
      "arn:aws:kms:us-east-1:123456789012:alias/adp-test-insights-evidence",
      var.insights_evidence_kms_key_arn,
    ])
    error_message = "Alias creation requires authorization on both the exact alias and its exact target key."
  }
}

run "insights_requires_existing_key" {
  command = plan
  variables { enable_insights_deployment = true }
  expect_failures = [aws_iam_role.insights_deployment]
}

run "insights_rejects_foreign_account_key" {
  command = plan
  variables {
    enable_insights_deployment    = true
    insights_evidence_kms_key_arn = "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000001"
  }
  expect_failures = [aws_iam_role.insights_deployment]
}

run "insights_rejects_foreign_region_key" {
  command = plan
  variables {
    enable_insights_deployment    = true
    insights_evidence_kms_key_arn = "arn:aws:kms:us-west-2:123456789012:key/00000000-0000-0000-0000-000000000001"
  }
  expect_failures = [aws_iam_role.insights_deployment]
}

run "insights_rejects_wildcard_key" {
  command = plan
  variables {
    enable_insights_deployment    = true
    insights_evidence_kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/*"
  }
  expect_failures = [var.insights_evidence_kms_key_arn]
}
