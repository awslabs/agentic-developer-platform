mock_provider "aws" {}
variables {
  aws_account_id       = "000000000000"
  aws_region           = "us-east-1"
  connection_role_name = "example-product-connection"
  reader_scope         = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  workload = {
    kind                       = "lambda"
    resource_arn               = "arn:aws:lambda:us-east-1:000000000000:function:example"
    telemetry_arn              = "arn:aws:logs:us-east-1:000000000000:log-group:/aws/lambda/example:*"
    native_space_id            = "space-one"
    diagnostic_access          = true
    replace_association        = true
    replacement_association_id = "association-one"
  }
}
run "update_authorizes_both_required_resources_only" {
  command = plan
  assert {
    condition = [for s in jsondecode(aws_iam_policy.connection.policy).Statement : s.Resource if s.Action == "aidevops:UpdateAssociation"] == [
      ["arn:aws:aidevops:us-east-1:000000000000:agentspace/space-one", "arn:aws:aidevops:us-east-1:000000000000:agentspace/space-one/association/association-one"]
    ]
    error_message = "Updates must authorize the parent space AND only the exact selected association."
  }
}
run "replacement_requires_an_exact_association" {
  command = plan
  variables {
    workload = {
      kind                       = "lambda"
      resource_arn               = "arn:aws:lambda:us-east-1:000000000000:function:example"
      telemetry_arn              = "arn:aws:logs:us-east-1:000000000000:log-group:/aws/lambda/example:*"
      native_space_id            = "space-one"
      diagnostic_access          = true
      replace_association        = true
      replacement_association_id = "*"
    }
  }
  expect_failures = [var.workload]
}
run "reader_creation_requires_the_immutable_boundary" {
  command = plan
  assert {
    condition = length([for s in jsondecode(aws_iam_policy.connection.policy).Statement : s if s.Effect == "Allow" && s.Action == "iam:CreateRole"]) == 1 && alltrue([for s in jsondecode(aws_iam_policy.connection.policy).Statement :
      s.Resource == "arn:aws:iam::000000000000:role/adp-devops-reader-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" &&
      s.Condition.StringEquals["aws:RequestTag/adp:scope"] == var.reader_scope &&
      s.Condition.StringEquals["iam:PermissionsBoundary"] == output.reader_permissions_boundary_arn
      if s.Effect == "Allow" && s.Action == "iam:CreateRole"
    ])
    error_message = "Creating the selected reader requires both its scope tag and exact boundary."
  }
  assert {
    condition = length([for s in jsondecode(aws_iam_policy.connection.policy).Statement : s
      if s.Effect == "Deny" && s.Action == "iam:CreateRole" &&
      try(s.Condition.StringNotEquals["iam:PermissionsBoundary"], "") == output.reader_permissions_boundary_arn
    ]) == 1
    error_message = "An absent or different boundary must be explicitly denied."
  }
  assert {
    condition = length([for s in jsondecode(aws_iam_policy.connection.policy).Statement : s if s.Effect == "Allow" && s.Action == "iam:AttachRolePolicy"]) == 1 && alltrue([for s in jsondecode(aws_iam_policy.connection.policy).Statement :
      s.Condition.StringEquals["iam:PolicyARN"] == output.reader_permissions_boundary_arn &&
      s.Condition.StringEquals["aws:ResourceTag/adp:scope"] == var.reader_scope
      if s.Effect == "Allow" && s.Action == "iam:AttachRolePolicy"
    ])
    error_message = "Only the same immutable read policy can be attached."
  }
  assert {
    condition = length(setintersection(toset(flatten([for s in jsondecode(aws_iam_policy.connection.policy).Statement : [s.Action] if s.Effect == "Allow"])),
    toset(["iam:PutRolePolicy", "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary", "iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion", "iam:DeletePolicyVersion", "iam:DeletePolicy", "iam:UpdateAssumeRolePolicy"]))) == 0
    error_message = "The setup connection must not receive policy, trust or boundary editing authority."
  }
  assert {
    condition = alltrue([for action in ["iam:PutRolePolicy", "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary", "iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion", "iam:DeletePolicyVersion", "iam:DeletePolicy", "iam:UpdateAssumeRolePolicy"] :
      contains(flatten([for s in jsondecode(aws_iam_policy.connection.policy).Statement : [s.Action] if s.Effect == "Deny"]), action)
    ])
    error_message = "Boundary and reader policy edits must remain denied even beside broader connection grants."
  }
}
run "boundary_is_only_selected_diagnostic_reads" {
  command = plan
  assert {
    condition = jsondecode(aws_iam_policy.reader.policy).Statement == [
      { Effect = "Allow", Action = "cloudtrail:LookupEvents", Resource = ["*"], Condition = { StringEquals = { "aws:RequestedRegion" = "us-east-1" } } },
      { Effect = "Allow", Action = "lambda:GetFunction", Resource = [var.workload.resource_arn] },
      { Effect = "Allow", Action = "lambda:GetFunctionEventInvokeConfig", Resource = [var.workload.resource_arn] },
      { Effect = "Allow", Action = "logs:FilterLogEvents", Resource = [var.workload.telemetry_arn] }
    ]
    error_message = "The boundary must equal the exact Lambda diagnostic read specification."
  }
  assert {
    condition     = alltrue([for s in jsondecode(aws_iam_policy.connection.policy).Statement : s.Action == "cloudtrail:LookupEvents" && s.Condition.StringEquals["aws:RequestedRegion"] == "us-east-1" if s.Resource == "*"])
    error_message = "Only regional CloudTrail event history may use Resource:*."
  }
}
run "ecs_boundary_preserves_selected_resources_without_diagnostics" {
  command = plan
  variables {
    workload = {
      kind                = "ecs"
      resource_arn        = "arn:aws:ecs:us-east-1:000000000000:service/selected/api"
      telemetry_arn       = "arn:aws:logs:us-east-1:000000000000:log-group:/ecs/selected:*"
      native_space_id     = "space-one"
      diagnostic_access   = false
      replace_association = false
    }
  }
  assert {
    condition = jsondecode(aws_iam_policy.reader.policy).Statement == [
      { Effect = "Allow", Action = "ecs:DescribeClusters", Resource = ["arn:aws:ecs:us-east-1:000000000000:cluster/selected"] },
      { Effect = "Allow", Action = "ecs:DescribeServices", Resource = [var.workload.resource_arn] },
      { Effect = "Allow", Action = "logs:FilterLogEvents", Resource = [var.workload.telemetry_arn] }
    ]
    error_message = "ECS must receive only its selected cluster, service and log reads."
  }
}
