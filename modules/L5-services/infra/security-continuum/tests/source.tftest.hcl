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
    condition     = !strcontains(aws_iam_role_policy.connection[0].policy, "DeleteEnvironment") && !strcontains(aws_iam_role_policy.connection[0].policy, "iam:")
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
      for statement in jsondecode(aws_iam_role_policy.connection[0].policy).Statement :
      startswith(statement.Condition.StringLike["s3:prefix"], "continuum/source/")
      if contains(statement.Action, "s3:ListBucket")
    ])
    error_message = "Runtime connection listing remains bound to this Product's source prefix."
  }
  assert {
    condition     = length(aws_iam_role_policy.connection) == 1 && length(aws_iam_policy.connection) == 0 && length(aws_iam_role_policy_attachment.connection) == 0
    error_message = "Existing manifests must retain their inline connection policy without adding a managed attachment."
  }
}

run "managed_connection_does_not_consume_inline_quota" {
  command = plan
  variables {
    selection = {
      account_id             = "000000000000"
      region                 = "us-east-1"
      tenant_id              = "fictional-tenant"
      product_id             = "fictional-product"
      project_id             = "fictional-project"
      source_connection_id   = "fictional-connection"
      connection_role_name   = "FictionalProductConnection"
      source_bucket          = "fictional-product-source"
      external_id            = "fictional-continuum-external-id-0123456789"
      connection_policy_mode = "managed"
    }
  }
  assert {
    condition     = length(aws_iam_role_policy.connection) == 0 && length(aws_iam_policy.connection) == 1 && length(aws_iam_role_policy_attachment.connection) == 1
    error_message = "Managed mode must install exactly one dedicated policy and attachment, with no connection inline policy."
  }
  assert {
    condition     = aws_iam_role_policy_attachment.connection[0].role == var.selection.connection_role_name && aws_iam_policy.connection[0].path == "/adp/l5/"
    error_message = "Attach the dedicated policy only to the selected Product connection."
  }
  assert {
    condition     = !strcontains(aws_iam_policy.connection[0].policy, "DeleteEnvironment") && !strcontains(aws_iam_policy.connection[0].policy, "iam:")
    error_message = "Managed mode must not broaden runtime authority."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_policy.connection[0].policy).Statement :
      statement.Resource == "arn:aws:s3:::${var.selection.source_bucket}" && statement.Condition.StringLike["s3:prefix"] == "continuum/source/${sha256("${var.selection.tenant_id}:${var.selection.product_id}:${var.selection.project_id}")}/*"
      if contains(statement.Action, "s3:ListBucket")
    ])
    error_message = "Managed connection listing remains bound to this Product's exact source prefix."
  }
}
