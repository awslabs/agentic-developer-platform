mock_provider "aws" {}

variables {
  selection = {
    account_id           = "000000000000"
    region               = "us-east-1"
    tenant_id            = "fictional-tenant"
    product_id           = "fictional-product"
    project_id           = "fictional-project"
    source_connection_id = "fictional-connection"
    connection_role_name = "FictionalProductConnection"
    source_bucket        = "fictional-product-source"
    external_id          = "fictional-continuum-external-id-0123456789"
  }
}

run "bounded_product_source" {
  command = plan
  assert {
    condition     = aws_iam_role.integration.path == "/continuum/integrations/"
    error_message = "The native service requires a dedicated integration-role path."
  }
  assert {
    condition     = jsondecode(aws_iam_role.integration.assume_role_policy).Statement[0].Condition.StringEquals["sts:ExternalId"] == var.selection.external_id
    error_message = "The service trust must require this Product's external ID."
  }
  assert {
    condition     = !strcontains(aws_iam_role_policy.connection.policy, "DeleteEnvironment") && !strcontains(aws_iam_role_policy.connection.policy, "iam:")
    error_message = "Runtime connection must not delete retained results or change IAM."
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.integration.policy, "continuum-patches/*") && !strcontains(aws_iam_role_policy.integration.policy, "s3:Delete")
    error_message = "Patch delivery is bounded and cannot delete source or evidence."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.integration.policy).Statement :
      statement.Resource == "arn:aws:s3:::${var.selection.source_bucket}" && !can(statement.Condition)
      if contains(statement.Action, "s3:ListBucket")
    ])
    error_message = "Native integration validation requires unprefixed listing of only the selected bucket."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.integration.policy).Statement :
      startswith(statement.Resource, "arn:aws:s3:::${var.selection.source_bucket}/continuum/") || statement.Resource == "arn:aws:s3:::${var.selection.source_bucket}/continuum-patches/*"
      if contains(statement.Action, "s3:GetObject") || contains(statement.Action, "s3:PutObject")
    ])
    error_message = "Bucket validation must not broaden source or patch object access."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.connection.policy).Statement :
      startswith(statement.Condition.StringLike["s3:prefix"], "continuum/source/")
      if contains(statement.Action, "s3:ListBucket")
    ])
    error_message = "Runtime connection listing remains bound to this Product's source prefix."
  }
}
