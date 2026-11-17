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
