mock_provider "aws" {
  mock_resource "aws_iam_instance_profile" {
    defaults = { arn = "arn:aws:iam::000000000000:instance-profile/example-guest" }
  }
}

variables {
  account_id                     = "000000000000"
  region                         = "us-east-1"
  deployment_id                  = "example-deployment"
  vpc_id                         = "vpc-0123456789abcdef0"
  private_subnet_id              = "subnet-0123456789abcdef0"
  gateway_security_group_id      = "sg-11111111111111111"
  ssm_endpoint_security_group_id = "sg-22222222222222222"
  controller_principal_arn       = "arn:aws:iam::000000000000:role/example-controller"
  image_id                       = "ami-0123456789abcdef0"
  source_revision                = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  template_revision              = "example-r1"
  instance_size                  = "t3.small"
  workspace_disk_gb              = 40
  kms_key_arn                    = "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000000"
}

run "private_base" {
  command = apply

  assert {
    condition     = aws_launch_template.guest.image_id == var.image_id && aws_launch_template.guest.metadata_options[0].http_tokens == "required"
    error_message = "The approved AMI and IMDSv2 must be pinned."
  }
  assert {
    condition     = aws_launch_template.guest.network_interfaces[0].associate_public_ip_address == "false" && aws_launch_template.guest.block_device_mappings[0].ebs[0].encrypted
    error_message = "Guest must be private with an encrypted root volume."
  }
  assert {
    condition     = aws_launch_template.guest.block_device_mappings[0].ebs[0].delete_on_termination && length(aws_launch_template.guest.block_device_mappings) == 1
    error_message = "Only the replaceable root belongs to the launch template."
  }
  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.dashboard) == 0 && aws_vpc_security_group_egress_rule.ssm.referenced_security_group_id == var.ssm_endpoint_security_group_id
    error_message = "Dashboard is default-off; outbound SSM is private."
  }
  assert {
    condition     = aws_iam_role_policy_attachment.guest_ssm.policy_arn == "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore" && !strcontains(aws_iam_role.guest.assume_role_policy, "bedrock")
    error_message = "Guest must not inherit the controller policy."
  }
  assert {
    condition     = length([for statement in jsondecode(aws_iam_role_policy.controller.policy).Statement : statement if try(statement.Sid == "OperateOwnedInstances" && statement.Condition.StringEquals["aws:ResourceTag/adp:deployment-id"] == var.deployment_id && statement.Condition.Null["aws:ResourceTag/adp:owner-id"] == "false", false)]) == 1
    error_message = "Controller operations must require deployment and owner tags."
  }
}

run "approved_host_gateway" {
  command = apply
  variables {
    run_table_arn       = "arn:aws:dynamodb:us-east-1:000000000000:table/example-runs"
    gateway_execute_arn = "arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev"
  }

  assert {
    condition = length(aws_iam_role_policy.guest_gateway) == 1 && jsondecode(aws_iam_role_policy.guest_gateway[0].policy).Statement == [
      {
        Effect   = "Allow"
        Action   = ["execute-api:Invoke"]
        Resource = ["arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev/POST/agent/model/*/invoke", "arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev/POST/agent/crew/model-token/refresh", "arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev/POST/agent/crew/host-restore/context", "arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev/POST/agent/crew/host-restore/grant", "arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev/POST/agent/crew/host-restore/release"]
      }
    ]
    error_message = "The guest can only invoke the approved gateway model, token refresh, and host restore routes, not Bedrock or other API routes."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.controller_run_registry[0].policy).Statement == [
      {
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem", "dynamodb:Query", "dynamodb:DeleteItem"]
        Resource = var.run_table_arn
      }
    ]
    error_message = "Mint, renewal and revocation require item-level actions on only the selected run table."
  }
}

run "reject_foreign_gateway" {
  command = plan
  variables {
    run_table_arn       = "arn:aws:dynamodb:us-east-1:000000000000:table/example-runs"
    gateway_execute_arn = "arn:aws:execute-api:us-east-1:111111111111:exampleapi/dev"
  }
  expect_failures = [aws_iam_role_policy.guest_gateway]
}

run "gateway_only_dashboard" {
  command = apply
  variables { dashboard_enabled = true }

  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.dashboard) == 1 && aws_vpc_security_group_ingress_rule.dashboard[0].referenced_security_group_id == var.gateway_security_group_id
    error_message = "Dashboard access may only originate at the selected gateway group."
  }
}

run "reject_oversized_disk" {
  command = plan
  variables { workspace_disk_gb = 20000 }
  expect_failures = [aws_launch_template.guest]
}

run "reject_broad_dashboard_source" {
  command = plan
  variables { gateway_security_group_id = "0.0.0.0/0" }
  expect_failures = [var.gateway_security_group_id]
}
