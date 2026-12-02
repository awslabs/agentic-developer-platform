mock_provider "aws" {
  mock_data "aws_caller_identity" { defaults = { account_id = "123456789012" } }
  mock_data "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
}
variables {
  name_prefix  = "adp-test"
  environment  = "test"
  aws_region   = "us-east-1"
  cluster_name = "adp-test-eks-cluster"
  repository   = "example/platform"
}

run "continuous_authority_defaults_off" {
  command = plan
  variables {
    enable_insights_workload_ceilings = true
    insights_evidence_kms_key_arn     = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000001"
  }
  assert {
    condition = alltrue(flatten([for policy in aws_iam_policy.insights_workload_ceiling : [
      for statement in jsondecode(policy.policy).Statement : !contains(try(statement.Action, []), "execute-api:Invoke")
    ]]))
    error_message = "Unconfigured ceilings must not allow service API invocation."
  }
}

run "continuous_worker_has_exact_routes" {
  command = plan
  variables {
    enable_insights_workload_ceilings  = true
    insights_evidence_kms_key_arn      = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000001"
    insights_continuous_gateway_api_id = "a1b2c3d4e5"
  }
  assert {
    condition = toset(one([for statement in jsondecode(aws_iam_policy.insights_workload_ceiling["worker-reader"].policy).Statement : statement.Resource
      if statement.Effect == "Allow" && contains(try(statement.Action, []), "execute-api:Invoke")])) == toset([
      "arn:aws:execute-api:us-east-1:123456789012:a1b2c3d4e5/test/GET/internal/v1/collection-jobs/insights-selections",
      "arn:aws:execute-api:us-east-1:123456789012:a1b2c3d4e5/test/POST/internal/v1/collection-jobs/insights-admission",
      "arn:aws:execute-api:us-east-1:123456789012:a1b2c3d4e5/test/POST/internal/v1/collection-jobs/insights-source-renewal",
      "arn:aws:execute-api:us-east-1:123456789012:a1b2c3d4e5/test/GET/internal/v1/collection-jobs/*/*/insights-readback",
      "arn:aws:execute-api:us-east-1:123456789012:a1b2c3d4e5/test/GET/internal/v1/insights/usage-export",
      "arn:aws:execute-api:us-east-1:123456789012:a1b2c3d4e5/test/GET/agent/service/v1/insights/export"
    ])
    error_message = "The controller may invoke only its six method/path resources on the selected API."
  }
  assert {
    condition = alltrue([for statement in jsondecode(aws_iam_policy.insights_workload_ceiling["emitter"].policy).Statement :
      !contains(try(statement.Action, []), "execute-api:Invoke")
    ])
    error_message = "Enabling the controller must not extend emitter service authority."
  }
  assert {
    condition = !contains(one([for statement in jsondecode(aws_iam_policy.insights_workload_ceiling["worker-reader"].policy).Statement :
    statement.NotAction if can(statement.NotAction)]), "iam:PutRolePolicy")
    error_message = "The controller must not receive IAM mutation authority."
  }
}
