mock_provider "aws" {}
variables {
  aws_account_id       = "123456789012"
  aws_region           = "us-east-1"
  connection_role_name = "product-connection"
  agent_space_id       = "selected-space"
}
run "exact_native_scope" {
  command = plan
  assert {
    condition     = jsondecode(aws_iam_policy.connection.policy).Statement[0].Resource == "arn:aws:aidevops:us-east-1:123456789012:agentspace/selected-space"
    error_message = "Operational review access must be confined to the selected space."
  }
  assert {
    condition = (
      length(jsondecode(aws_iam_policy.connection.policy).Statement) == 1 &&
      length(jsondecode(aws_iam_policy.connection.policy).Statement[0].Action) == 15 &&
      contains(jsondecode(aws_iam_policy.connection.policy).Statement[0].Action, "aidevops:ListExecutions") &&
      !contains(jsondecode(aws_iam_policy.connection.policy).Statement[0].Action, "aidevops:CreateBacklogTask") &&
      jsondecode(aws_iam_policy.connection.policy).Statement[0].Condition.StringEquals["aws:RequestedRegion"] == "us-east-1"
    )
    error_message = "This prerequisite cannot grant native investigation submission or another region."
  }
}
