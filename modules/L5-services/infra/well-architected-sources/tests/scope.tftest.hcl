mock_provider "aws" {}

variables {
  selection = {
    account_id           = "000000000000"
    region               = "us-east-1"
    tenant_id            = "test-tenant"
    product_id           = "test-product"
    project_id           = "test-project"
    connection_role_name = "SelectedConnection"
    source_bucket        = "selected-wa-archive"
  }
}

run "source_only_permissions" {
  command = plan
  assert {
    condition = jsondecode(aws_iam_role_policy.source_reader.policy).Statement == [{
      Effect   = "Allow", Action = ["s3:GetObjectVersion"],
      Resource = "arn:aws:s3:::selected-wa-archive/l5/well_architected/work/*"
    }]
    error_message = "The source role may read only versioned Well-Architected work archives, with no discovery, writes or role chaining."
  }
  assert {
    condition = jsondecode(aws_iam_role.source_reader.assume_role_policy).Statement[0].Condition == {
      StringEquals = { "aws:SourceAccount" = "000000000000" }
      ArnLike      = { "aws:SourceArn" = "arn:aws:wellarchitected:us-east-1:000000000000:agent-profile/*" }
    }
    error_message = "Trust must be restricted to the selected account and regional profile."
  }
  assert {
    condition = (
      aws_iam_role_policy.connection.role == "SelectedConnection" &&
      jsondecode(aws_iam_role_policy.connection.policy).Statement[4].Resource == local.role_arn &&
      jsondecode(aws_iam_role_policy.connection.policy).Statement[5].Resource == "arn:aws:s3:::selected-wa-archive"
    )
    error_message = "Connection must receive only the selected role pass permission and bucket inspection."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.connection.policy).Statement[7] == {
      Sid      = "TagOwnedProfileAtCreation"
      Effect   = "Allow"
      Action   = ["wellarchitected:TagResource"]
      Resource = "arn:aws:wellarchitected:us-east-1:000000000000:agent-profile/adp-wa-*"
      Condition = {
        StringEquals                = { "aws:RequestedRegion" = "us-east-1" }
        StringLike                  = { "aws:RequestTag/adp:scope" = "?*" }
        "ForAllValues:StringEquals" = { "aws:TagKeys" = ["adp:scope"] }
      }
    }
    error_message = "Only ADP-created regional profiles may receive the mandatory nonempty ownership tag; unrelated tags and untagging remain unauthorized."
  }
}

run "wildcard_connection_rejected" {
  command = plan
  variables {
    selection = {
      account_id           = "000000000000", region = "us-east-1", tenant_id = "test-tenant", product_id = "test-product", project_id = "test-project",
      connection_role_name = "*", source_bucket = "selected-wa-archive"
    }
  }
  expect_failures = [var.selection]
}
