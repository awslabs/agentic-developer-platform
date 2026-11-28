mock_provider "aws" {}
variables {
  aws_account_id       = "000000000000"
  aws_region           = "us-east-1"
  connection_role_name = "example-product-connection"
  reader_scope         = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
run "only_selected_reader_can_be_provisioned" {
  command = plan
  assert {
    condition     = alltrue([for statement in jsondecode(aws_iam_policy.connection.policy).Statement : statement.Resource == "arn:aws:iam::000000000000:role/adp-devops-reader-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
    error_message = "Every IAM operation must select the single derived reader role."
  }
  assert {
    condition     = jsondecode(aws_iam_policy.connection.policy).Statement[1].Condition.StringEquals["aws:RequestTag/adp:scope"] == var.reader_scope && jsondecode(aws_iam_policy.connection.policy).Statement[2].Condition.StringEquals["aws:ResourceTag/adp:scope"] == var.reader_scope
    error_message = "Both creation and policy installation require the exact scope tag."
  }
  assert {
    condition     = jsondecode(aws_iam_policy.connection.policy).Statement[3].Condition.StringEquals["iam:PassedToService"] == "aidevops.amazonaws.com"
    error_message = "The role can only be passed to DevOps Agent."
  }
}
run "diagnostics_keep_account_history_separate_from_workload_reads" {
  command = plan
  variables {
    workload = {
      kind                = "lambda"
      resource_arn        = "arn:aws:lambda:us-east-1:000000000000:function:example"
      telemetry_arn       = "arn:aws:logs:us-east-1:000000000000:log-group:/aws/lambda/example:*"
      native_space_id     = "space-one"
      diagnostic_access   = true
      replace_association = true
    }
  }
  assert {
    condition     = alltrue([for s in jsondecode(aws_iam_policy.connection.policy).Statement : s.Action == "cloudtrail:LookupEvents" && s.Condition.StringEquals["aws:RequestedRegion"] == "us-east-1" if s.Resource == "*"])
    error_message = "Only regional CloudTrail event history may use Resource:*."
  }
  assert {
    condition     = length([for s in jsondecode(aws_iam_policy.connection.policy).Statement : s if s.Action == "lambda:GetFunctionEventInvokeConfig" && s.Resource == var.workload.resource_arn]) == 1
    error_message = "Retry configuration must select the exact function."
  }
  assert {
    condition     = length([for s in jsondecode(aws_iam_policy.connection.policy).Statement : s if s.Action == "aidevops:UpdateAssociation" && s.Resource == "arn:aws:aidevops:us-east-1:000000000000:agentspace/space-one"]) == 1
    error_message = "Only the selected native space may update its association."
  }
}
