mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = {
      arn = "arn:aws:iam::123456789012:role/adp-tools-dev-gateway"
      id  = "adp-tools-dev-gateway"
    }
  }
  mock_resource "aws_kms_key" {
    defaults = {
      arn    = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000001"
      key_id = "00000000-0000-0000-0000-000000000001"
    }
  }
  mock_resource "aws_bedrockagentcore_gateway" {
    defaults = {
      gateway_arn = "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/example"
      gateway_id  = "example"
      gateway_url = "https://tools.example.invalid/mcp"
    }
  }
}

variables {
  aws_account_id       = "123456789012"
  adp_gateway_role_arn = "arn:aws:iam::123456789012:role/adp-gateway"
}

run "gateway_without_targets" {
  command = apply

  assert {
    condition     = aws_bedrockagentcore_gateway.tools.name == "adp-tools" && aws_bedrockagentcore_gateway.tools.authorizer_type == "AWS_IAM"
    error_message = "Only the ADP tools IAM gateway must be created."
  }
  assert {
    condition     = aws_bedrockagentcore_gateway.tools.kms_key_arn == aws_kms_key.gateway.arn && aws_kms_key.gateway.enable_key_rotation
    error_message = "Gateway data must use the rotating customer-managed key."
  }
  assert {
    condition = (
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[0].Principal.AWS == var.adp_gateway_role_arn &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Effect == "Deny" &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Condition.ArnNotEquals["aws:PrincipalArn"] == var.adp_gateway_role_arn
    )
    error_message = "The gateway policy must allow the ADP role and explicitly deny all other callers."
  }
  assert {
    condition     = length(aws_bedrockagentcore_gateway_target.tools) == 0 && length(aws_iam_role_policy.gateway_targets) == 0
    error_message = "No target or Lambda permission may be created by default."
  }
}

run "explicit_target" {
  command = apply
  variables {
    cognito_user_pool_id = "us-east-1_Example001"
    discovery_url        = "https://login.example.invalid/.well-known/openid-configuration"
    targets = [{
      name             = "example-tool"
      lambda_arn       = "arn:aws:lambda:us-east-1:123456789012:function:example-tool"
      tool_name        = "example_tool"
      tool_description = "A fictional test tool"
      input_properties = [{ name = "query", type = "string", description = "Search input", required = true }]
    }]
  }
  assert {
    condition     = length(aws_bedrockagentcore_gateway_target.tools) == 1 && aws_bedrockagentcore_gateway_target.tools["example-tool"].name == "example-tool"
    error_message = "Only configured targets must be attached."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.gateway_targets[0].policy).Statement[0].Resource == ["arn:aws:lambda:us-east-1:123456789012:function:example-tool"]
    error_message = "The gateway execution role must invoke only configured Lambda targets."
  }
}

run "deny_incomplete_login_reference" {
  command = plan
  variables {
    cognito_user_pool_id = "us-east-1_Example001"
  }
  expect_failures = [aws_bedrockagentcore_gateway.tools]
}

run "deny_other_account_caller" {
  command = plan
  variables {
    adp_gateway_role_arn = "arn:aws:iam::000000000000:role/adp-gateway"
  }
  expect_failures = [var.adp_gateway_role_arn]
}

run "deny_other_account_target" {
  command = plan
  variables {
    targets = [{
      name             = "example-tool"
      lambda_arn       = "arn:aws:lambda:us-east-1:000000000000:function:example-tool"
      tool_name        = "example_tool"
      tool_description = "A fictional test tool"
    }]
  }
  expect_failures = [var.targets]
}
