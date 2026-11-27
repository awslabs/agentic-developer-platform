mock_provider "aws" {}
variables {
  region                 = "us-east-1"
  connection_name        = "example-connection"
  adp_account_id         = "123456789012"
  target_account_id      = "000000000000"
  adp_profile            = "example"
  adp_vpc_id             = "vpc-00000000000000000"
  adp_subnet_ids         = ["subnet-00000000000000000"]
  adp_cluster_name       = "example-cluster"
  operator_principal_arn = "arn:aws:iam::123456789012:role/example-operator"
}
run "tagged_rule_creation" {
  command = plan
  assert {
    condition = anytrue([for statement in jsondecode(aws_iam_role_policy.setup.policy).Statement :
      statement.Sid == "CreateOwnedRules" && try(
        statement.Action == "ec2:AuthorizeSecurityGroupIngress" &&
        statement.Resource == "arn:aws:ec2:us-east-1:123456789012:security-group-rule/*" &&
        statement.Condition.StringEquals["aws:RequestTag/Connection"] == "example-connection" &&
      statement.Condition.StringEquals["aws:RequestTag/ManagedBy"] == "superplane-cluster-connectivity", false)
    ])
    error_message = "Tagged endpoint ingress needs rule-level authorization limited to this connection."
  }
}
