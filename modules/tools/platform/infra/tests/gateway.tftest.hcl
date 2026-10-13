mock_provider "aws" {
  mock_data "aws_lambda_function" {
    defaults = {
      arn  = "arn:aws:lambda:us-east-1:123456789012:function:adp-cyber-tools-shared"
      role = "arn:aws:iam::123456789012:role/adp-cyber-tools-shared-lambda"
      environment = [{ variables = {
        ADP_TOOLS_ASSERTION_KEY_ARN = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000001"
        ADP_TOOLS_FACADE_ROLE_ARN   = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
      } }]
    }
  }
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
      gateway_arn = "arn:aws:bedrock-agentcore:us-east-1:123456789012:gateway/adp-tools-example"
      gateway_id  = "adp-tools-example"
      gateway_url = "https://tools.example.invalid/mcp"
    }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:/aws/codebuild/adp-tools-dev-facade-build" }
  }
  mock_resource "aws_codebuild_project" {
    defaults = { arn = "arn:aws:codebuild:us-east-1:123456789012:project/adp-tools-dev-facade-build" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { arn = "arn:aws:ecr:us-east-1:123456789012:repository/adp-tools-facade" }
  }
  mock_resource "aws_dynamodb_table" {
    defaults = { arn = "arn:aws:dynamodb:us-east-1:123456789012:table/adp-tools-dev-executions" }
  }
}

run "deny_other_same_account_caller" {
  command = plan
  variables {
    tools_facade_role_arn = "arn:aws:iam::123456789012:role/adp-dev-role-gateway-service"
  }
  expect_failures = [var.tools_facade_role_arn]
}

variables {
  aws_account_id        = "123456789012"
  tools_facade_role_arn = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
}

run "gateway_without_targets" {
  command = apply

  assert {
    condition     = aws_ecr_repository.facade.name == "adp-tools-facade" && aws_ecr_repository.facade.image_tag_mutability == "IMMUTABLE"
    error_message = "The façade must publish to its own immutable ECR repository."
  }

  assert {
    condition = (
      aws_dynamodb_table.executions.hash_key == "execution_id" &&
      aws_dynamodb_table.executions.point_in_time_recovery[0].enabled &&
      aws_dynamodb_table.executions.ttl[0].attribute_name == "retention_ttl" &&
      anytrue([for index in aws_dynamodb_table.executions.global_secondary_index :
        index.name == "cleanup-due" && index.hash_key == "cleanup_partition" && index.range_key == "next_cleanup_at"
      ]) &&
      output.execution_table_name == "adp-tools-dev-executions"
    )
    error_message = "Tool executions must use their own recoverable durable table."
  }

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
      aws_bedrockagentcore_gateway.tools.protocol_configuration[0].mcp[0].search_type == "SEMANTIC" &&
      aws_bedrockagentcore_gateway.tools.protocol_configuration[0].mcp[0].session_configuration[0].session_timeout_in_seconds == 900 &&
      aws_bedrockagentcore_gateway.tools.protocol_configuration[0].mcp[0].streaming_configuration[0].enable_response_streaming &&
      length(aws_bedrockagentcore_gateway.tools.interceptor_configuration) == 0 &&
      length(aws_iam_role_policy.gateway_interceptor) == 0 &&
      length(aws_kms_key.assertion) == 0 &&
      output.caller_role_arn == var.tools_facade_role_arn
    )
    error_message = "The gateway must enable semantic search, sessions and streaming without a future interceptor."
  }
  assert {
    condition = (
      jsondecode(aws_iam_role.gateway.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == var.aws_account_id &&
      jsondecode(aws_iam_role.gateway.assume_role_policy).Statement[0].Condition.ArnLike["aws:SourceArn"] == "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:gateway/adp-tools-*" &&
      startswith(aws_bedrockagentcore_gateway.tools.gateway_arn, "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:gateway/adp-tools-") &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[0].Principal.AWS == var.tools_facade_role_arn &&
      !contains(keys(jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[0]), "Condition")
    )
    error_message = "Only this account's AgentCore tools gateway may assume its role; direct calls allow only the ADP gateway role."
  }
  assert {
    condition = (
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[0].Principal.AWS == var.tools_facade_role_arn &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Effect == "Deny" &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Condition.ArnNotEquals["aws:PrincipalArn"] == var.tools_facade_role_arn
    )
    error_message = "The gateway policy must allow the ADP role and explicitly deny all other callers."
  }
  assert {
    condition     = length(aws_bedrockagentcore_gateway_target.tools) == 0 && length(aws_iam_role_policy.gateway_targets) == 0
    error_message = "No target or Lambda permission may be created by default."
  }
}

run "deny_crew_pod_role" {
  command = apply
  variables {
    tools_facade_role_arn = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
  }
  assert {
    condition = (
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[0].Principal.AWS == var.tools_facade_role_arn &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Principal == "*" &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Effect == "Deny" &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Action == "bedrock-agentcore:InvokeGateway" &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Resource == aws_bedrockagentcore_gateway.tools.gateway_arn &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Condition.ArnNotEquals["aws:PrincipalArn"] == var.tools_facade_role_arn &&
      jsondecode(aws_bedrockagentcore_resource_policy.gateway.policy).Statement[1].Condition.ArnNotEquals["aws:PrincipalArn"] != "arn:aws:iam::123456789012:role/crew-pod"
    )
    error_message = "The gateway must explicitly deny InvokeGateway to a different role, including crew pods."
  }
}

run "deny_other_account_interceptor" {
  command = plan
  variables {
    interceptor_lambda_arn = "arn:aws:lambda:us-east-1:000000000000:function:example-interceptor"
  }
  expect_failures = [var.interceptor_lambda_arn]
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
    tools_facade_role_arn = "arn:aws:iam::000000000000:role/adp-dev-role-tools-facade"
  }
  expect_failures = [var.tools_facade_role_arn]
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

run "deny_interceptor_without_verification_role" {
  command = plan
  variables {
    interceptor_lambda_arn = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
  }
  expect_failures = [var.interceptor_lambda_arn]
}

run "configured_interceptor" {
  command = apply
  variables {
    interceptor_lambda_arn         = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn = "arn:aws:iam::123456789012:role/example-interceptor"
  }
  assert {
    condition = (
      aws_bedrockagentcore_gateway.tools.interceptor_configuration[0].interception_points == toset(["REQUEST", "RESPONSE"]) &&
      aws_bedrockagentcore_gateway.tools.interceptor_configuration[0].interceptor[0].lambda[0].arn == var.interceptor_lambda_arn &&
      aws_bedrockagentcore_gateway.tools.interceptor_configuration[0].input_configuration[0].pass_request_headers &&
      jsondecode(aws_iam_role_policy.gateway_interceptor[0].policy).Statement[0].Resource == var.interceptor_lambda_arn &&
      aws_kms_key.assertion[0].key_usage == "SIGN_VERIFY" &&
      aws_kms_key.assertion[0].customer_master_key_spec == "RSA_2048" &&
      !contains(jsondecode(aws_kms_key.assertion[0].policy).Statement[0].Action, "kms:Sign") &&
      jsondecode(aws_kms_key.assertion[0].policy).Statement[1].Principal.AWS == var.tools_facade_role_arn &&
      jsondecode(aws_kms_key.assertion[0].policy).Statement[1].Action == "kms:Sign" &&
      jsondecode(aws_kms_key.assertion[0].policy).Statement[2].Principal.AWS == var.interceptor_execution_role_arn &&
      !contains(jsondecode(aws_kms_key.assertion[0].policy).Statement[2].Action, "kms:Sign") &&
      jsondecode(aws_kms_key.assertion[0].policy).Statement[3].Principal.AWS == data.aws_lambda_function.shared_tools[0].role &&
      jsondecode(aws_kms_key.assertion[0].policy).Statement[3].Action == "kms:Verify" &&
      output.assertion_signing_key_arn == aws_kms_key.assertion[0].arn
      && length(aws_bedrockagentcore_gateway_target.tools) == 3 &&
      jsondecode(aws_iam_role_policy.gateway_targets[0].policy).Statement[0].Resource == [data.aws_lambda_function.shared_tools[0].arn] &&
      alltrue([for target in values(aws_bedrockagentcore_gateway_target.tools) : target.target_configuration[0].mcp[0].lambda[0].lambda_arn == data.aws_lambda_function.shared_tools[0].arn])
    )
    error_message = "Only the configured interceptor may run at request and response points with forwarded headers."
  }
}


run "deny_shared_tools_without_matching_signer" {
  command = plan
  variables {
    interceptor_lambda_arn         = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn = "arn:aws:iam::123456789012:role/example-interceptor"
  }
  override_data {
    target = data.aws_lambda_function.shared_tools
    values = {
      arn  = "arn:aws:lambda:us-east-1:123456789012:function:adp-cyber-tools-shared"
      role = "arn:aws:iam::123456789012:role/adp-cyber-tools-shared-lambda"
      environment = [{ variables = {
        ADP_TOOLS_ASSERTION_KEY_ARN = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000002"
        ADP_TOOLS_FACADE_ROLE_ARN   = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
      } }]
    }
  }
  expect_failures = [
    aws_bedrockagentcore_gateway_target.tools["websearch"],
    aws_bedrockagentcore_gateway_target.tools["code-interpreter"],
    aws_bedrockagentcore_gateway_target.tools["browser"]
  ]
}

run "facade_identity_and_build" {
  command = apply
  variables {
    eks_oidc_provider_arn = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/A298CB7090905D7235ACFF04EC05F630"
    state_bucket          = "adp-terraform-state-123456789012"
  }
  assert {
    condition = (
      aws_iam_role.facade[0].name == "adp-dev-role-tools-facade" &&
      tolist(jsondecode(aws_iam_role.facade[0].assume_role_policy).Statement[0].Condition.StringEquals["oidc.eks.us-east-1.amazonaws.com/id/A298CB7090905D7235ACFF04EC05F630:sub"]) == tolist(["system:serviceaccount:adp-gateway:tools-facade", "system:serviceaccount:adp-gateway:tools-facade-reconciler"]) &&
      jsondecode(aws_iam_role.facade[0].assume_role_policy).Statement[0].Principal.Federated == "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/A298CB7090905D7235ACFF04EC05F630"
    )
    error_message = "Only the façade and its reconciler service accounts in the gateway namespace may assume the façade role."
  }
  assert {
    condition = (
      length(aws_kms_key.assertion) == 1 &&
      length(jsondecode(aws_kms_key.assertion[0].policy).Statement) == 2 &&
      jsondecode(aws_kms_key.assertion[0].policy).Statement[1].Principal.AWS == var.tools_facade_role_arn &&
      output.assertion_signing_key_arn == aws_kms_key.assertion[0].arn
    )
    error_message = "The façade needs its signing key as soon as it exists; no interceptor statement without an interceptor."
  }
  assert {
    condition = (
      jsondecode(aws_iam_role_policy.facade[0].policy).Statement[0].Resource == aws_bedrockagentcore_gateway.tools.gateway_arn &&
      jsondecode(aws_iam_role_policy.facade[0].policy).Statement[1].Action == "kms:Sign" &&
      contains(jsondecode(aws_iam_role_policy.facade[0].policy).Statement[2].Resource, aws_dynamodb_table.executions.arn)
    )
    error_message = "The façade role may invoke its gateway, sign assertions and use its own execution table, nothing else."
  }
  assert {
    condition = (
      aws_codebuild_project.facade_build[0].name == "adp-tools-dev-facade-build" &&
      aws_codebuild_project.facade_build[0].source[0].buildspec == "codebuild/bs-tools-facade-build.yml" &&
      aws_codebuild_project.facade_build[0].service_role == aws_iam_role.facade_build[0].arn &&
      jsondecode(aws_iam_role.facade_build[0].assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceArn"] == "arn:aws:codebuild:us-east-1:123456789012:project/adp-tools-dev-facade-build" &&
      output.facade_build_project_name == "adp-tools-dev-facade-build"
    )
    error_message = "The façade build project must be tools-owned, source-pinned and run only its own role."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.facade_build[0].policy).Statement[3].Resource == aws_ecr_repository.facade.arn
    error_message = "The build role publishes only to the façade repository."
  }
}

run "deny_facade_role_mismatch" {
  command = plan
  variables {
    eks_oidc_provider_arn = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/A298CB7090905D7235ACFF04EC05F630"
    tools_facade_role_arn = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade-other"
  }
  expect_failures = [var.tools_facade_role_arn]
}

run "credential_target" {
  command = apply
  variables {
    credential_target_url          = "https://api.example.invalid/dev"
    credential_target_api_arn      = "arn:aws:execute-api:us-east-1:123456789012:apiexample/dev"
    credential_broker_role_arn     = "arn:aws:iam::123456789012:role/adp-dev-gateway"
    interceptor_lambda_arn         = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn = "arn:aws:iam::123456789012:role/example-interceptor"
  }
  assert {
    condition = (
      length(aws_bedrockagentcore_gateway_target.credentials) == 1 &&
      aws_bedrockagentcore_gateway_target.credentials[0].name == "credentials" &&
      aws_bedrockagentcore_gateway_target.credentials[0].metadata_configuration[0].allowed_request_headers == toset(["x-adp-assertion"]) &&
      strcontains(aws_bedrockagentcore_gateway_target.credentials[0].target_configuration[0].mcp[0].open_api_schema[0].inline_payload[0].payload, "https://api.example.invalid/dev") &&
      !strcontains(aws_bedrockagentcore_gateway_target.credentials[0].target_configuration[0].mcp[0].open_api_schema[0].inline_payload[0].payload, "raw-read")
    )
    error_message = "Only the signed, narrow broker OpenAPI target is attached."
  }
  assert {
    condition = (
      length(jsondecode(aws_iam_role_policy.credential_target[0].policy).Statement[0].Resource) == 4 &&
      !contains(jsondecode(aws_iam_role_policy.credential_target[0].policy).Statement[0].Resource, "${var.credential_target_api_arn}/POST/internal/v1/credential-raw-read") &&
      aws_iam_role_policy.credential_broker_verify[0].role == "adp-dev-gateway" &&
      jsondecode(aws_kms_key.assertion[0].policy).Statement[4].Principal.AWS == var.credential_broker_role_arn
    )
    error_message = "Target IAM and KMS grants must exclude raw-read and other principals."
  }
}

run "credential_target_requires_interceptor" {
  command = plan
  variables {
    credential_target_url      = "https://api.example.invalid/dev"
    credential_target_api_arn  = "arn:aws:execute-api:us-east-1:123456789012:apiexample/dev"
    credential_broker_role_arn = "arn:aws:iam::123456789012:role/adp-dev-gateway"
  }
  expect_failures = [aws_bedrockagentcore_gateway_target.credentials]
}

run "credential_target_rejects_other_account" {
  command = plan
  variables {
    credential_target_url      = "https://api.example.invalid/dev"
    credential_target_api_arn  = "arn:aws:execute-api:us-east-1:000000000000:apiexample/dev"
    credential_broker_role_arn = "arn:aws:iam::123456789012:role/adp-dev-gateway"
  }
  expect_failures = [var.credential_target_api_arn]
}

run "core_tool_schemas" {
  command = plan
  variables {
    credential_target_url          = "https://api.example.invalid/dev"
    credential_target_api_arn      = "arn:aws:execute-api:us-east-1:123456789012:apiexample/dev"
    credential_broker_role_arn     = "arn:aws:iam::123456789012:role/adp-dev-gateway"
    interceptor_lambda_arn         = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn = "arn:aws:iam::123456789012:role/example-interceptor"
  }
  assert {
    condition     = toset([for schema in aws_bedrockagentcore_gateway_target.tools["websearch"].target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload : schema.name]) == toset(["search", "operation_get", "artifact_read", "execution_close"])
    error_message = "Search and its recovery tools must be discoverable."
  }
  assert {
    condition = alltrue([for schema in aws_bedrockagentcore_gateway_target.tools["websearch"].target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload :
      schema.name != "search" || toset(schema.input_schema[0].property[*].name) == toset(["execution_id", "request_id", "query", "adp_assertion"])
    ])
    error_message = "Search must expose its stable execution and request identifiers."
  }
  assert {
    condition     = length(aws_bedrockagentcore_gateway_target.tools["code-interpreter"].target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload) == 8 && length(aws_bedrockagentcore_gateway_target.tools["browser"].target_configuration[0].mcp[0].lambda[0].tool_schema[0].inline_payload) == 7
    error_message = "Interpreter and browser must expose their session and recovery tools."
  }
}

run "deny_missing_custom_tool_schema" {
  command = plan
  variables {
    credential_target_url          = "https://api.example.invalid/dev"
    credential_target_api_arn      = "arn:aws:execute-api:us-east-1:123456789012:apiexample/dev"
    credential_broker_role_arn     = "arn:aws:iam::123456789012:role/adp-dev-gateway"
    interceptor_lambda_arn         = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn = "arn:aws:iam::123456789012:role/example-interceptor"
    targets                        = [{ name = "unknown", lambda_arn = "arn:aws:lambda:us-east-1:123456789012:function:unknown", tool_name = "unknown", tool_description = "No schema" }]
  }
  expect_failures = [var.targets]
}

run "deny_shared_target_override" {
  command = plan
  variables {
    credential_target_url          = "https://api.example.invalid/dev"
    credential_target_api_arn      = "arn:aws:execute-api:us-east-1:123456789012:apiexample/dev"
    credential_broker_role_arn     = "arn:aws:iam::123456789012:role/adp-dev-gateway"
    interceptor_lambda_arn         = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn = "arn:aws:iam::123456789012:role/example-interceptor"
    targets = [{
      name      = "websearch", lambda_arn = "arn:aws:lambda:us-east-1:123456789012:function:other"
      tool_name = "search", tool_description = "Override"
    }]
  }
  expect_failures = [aws_bedrockagentcore_gateway_target.tools["websearch"]]
}

run "browser_consumer_can_verify_but_never_sign" {
  command = plan
  variables {
    interceptor_lambda_arn          = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn  = "arn:aws:iam::123456789012:role/example-interceptor"
    tools_browser_consumer_role_arn = "arn:aws:iam::123456789012:role/adp-cyber-tools-browser-service"
  }
  assert {
    condition = length([for statement in jsondecode(aws_kms_key.assertion[0].policy).Statement : statement
    if statement.Sid == "VerifyFromBrowserConsumerOnly" && statement.Principal.AWS == var.tools_browser_consumer_role_arn && statement.Action == "kms:Verify"]) == 1
    error_message = "The browser consumer may only verify the gateway assertion."
  }
}

run "reject_foreign_browser_consumer_role" {
  command = plan
  variables {
    tools_browser_consumer_role_arn = "arn:aws:iam::999999999999:role/adp-cyber-tools-browser-service"
  }
  expect_failures = [var.tools_browser_consumer_role_arn]
}

run "knowledge_mcp_target" {
  command = apply
  variables {
    knowledge_door_endpoint           = "https://door.example.invalid/mcp/"
    knowledge_door_vpc_id             = "vpc-12345678"
    knowledge_door_subnet_ids         = ["subnet-12345678", "subnet-87654321"]
    knowledge_door_security_group_ids = ["sg-12345678"]
    knowledge_door_routing_domain     = "internal-door.example.invalid"
    interceptor_lambda_arn            = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn    = "arn:aws:iam::123456789012:role/example-interceptor"
  }
  assert {
    condition = (
      aws_bedrockagentcore_gateway_target.knowledge[0].name == "knowledge" &&
      aws_bedrockagentcore_gateway_target.knowledge[0].target_configuration[0].mcp[0].mcp_server[0].endpoint == var.knowledge_door_endpoint &&
      aws_bedrockagentcore_gateway_target.knowledge[0].target_configuration[0].mcp[0].mcp_server[0].listing_mode == "DYNAMIC" &&
      length(aws_bedrockagentcore_gateway_target.knowledge[0].metadata_configuration) == 0 &&
      aws_bedrockagentcore_gateway_target.knowledge[0].private_endpoint[0].managed_vpc_resource[0].routing_domain == var.knowledge_door_routing_domain &&
      output.target_ids.knowledge == aws_bedrockagentcore_gateway_target.knowledge[0].target_id
    )
    error_message = "Knowledge must use a private MCP server target without forwarding unsigned client identity headers."
  }
}

run "knowledge_requires_private_route_and_interceptor" {
  command = plan
  variables {
    knowledge_door_endpoint        = "https://door.example.invalid/mcp/"
    interceptor_lambda_arn         = "arn:aws:lambda:us-east-1:123456789012:function:example-interceptor"
    interceptor_execution_role_arn = "arn:aws:iam::123456789012:role/example-interceptor"
  }
  expect_failures = [aws_bedrockagentcore_gateway_target.knowledge]
}
