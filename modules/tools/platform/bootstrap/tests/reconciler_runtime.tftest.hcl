mock_provider "aws" {}

variables {
  aws_account_id        = "123456789012"
  tools_facade_role_arn = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
  eks_oidc_provider_arn = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/A298CB7090905D7235ACFF04EC05F630"
}

run "standalone_install_can_reconcile_its_execution_table" {
  command = apply

  assert {
    condition = (
      aws_iam_role_policy.reconciler_provider[0].role == "adp-dev-role-tools-reconciler" &&
      aws_iam_role_policy.reconciler_provider[0].name == "adp-tools-cleanup-only-provider" &&
      length(jsondecode(aws_iam_role_policy.reconciler_provider[0].policy).Statement) == 6 &&
      jsondecode(aws_iam_role_policy.reconciler_provider[0].policy).Statement[4].Action == "dynamodb:Query" &&
      jsondecode(aws_iam_role_policy.reconciler_provider[0].policy).Statement[4].Resource == "${aws_dynamodb_table.executions.arn}/index/cleanup-due" &&
      toset(jsondecode(aws_iam_role_policy.reconciler_provider[0].policy).Statement[5].Action) == toset(["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:Scan"]) &&
      jsondecode(aws_iam_role_policy.reconciler_provider[0].policy).Statement[5].Resource == aws_dynamodb_table.executions.arn
    )
    error_message = "Standalone Tools bootstrap must grant only its cleanup index and execution records before the reconciler starts, without requiring a later core update."
  }
}
