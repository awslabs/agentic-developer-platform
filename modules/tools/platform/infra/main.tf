resource "aws_ecr_repository" "facade" {
  name                 = "adp-tools-facade"
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_dynamodb_table" "executions" {
  name         = "adp-tools-${var.environment}-executions"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "execution_id"
  attribute {
    name = "execution_id"
    type = "S"
  }
  attribute {
    name = "cleanup_partition"
    type = "S"
  }
  attribute {
    name = "next_cleanup_at"
    type = "N"
  }
  global_secondary_index {
    name            = "cleanup-due"
    hash_key        = "cleanup_partition"
    range_key       = "next_cleanup_at"
    projection_type = "ALL"
  }
  server_side_encryption {
    enabled = true
  }
  point_in_time_recovery {
    enabled = true
  }
  ttl {
    attribute_name = "retention_ttl"
    enabled        = true
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_kms_key" "gateway" {
  description             = "AgentCore tools gateway (${var.environment})"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AllowAccountIAM"
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${var.aws_account_id}:root" }
      Action    = "kms:*"
      Resource  = "*"
    }]
  })
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_kms_key" "assertion" {
  # The façade signs every tool call; the key must exist as soon as the façade
  # identity does, not only once an interceptor verifies the signatures. Its
  # policy names the façade role, which must therefore exist first.
  depends_on               = [aws_iam_role.facade]
  count                    = local.assertion_key_count
  description              = "Tools principal assertion signing (${var.environment})"
  key_usage                = "SIGN_VERIFY"
  customer_master_key_spec = "RSA_2048"
  deletion_window_in_days  = 30
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "AllowAccountIAM"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::${var.aws_account_id}:root" }
        Action    = ["kms:Create*", "kms:Describe*", "kms:Enable*", "kms:List*", "kms:Put*", "kms:Update*", "kms:Revoke*", "kms:Disable*", "kms:Get*", "kms:Delete*", "kms:ScheduleKeyDeletion", "kms:CancelKeyDeletion"]
        Resource  = "*"
      },
      {
        Sid       = "SignFromFacadeOnly"
        Effect    = "Allow"
        Principal = { AWS = var.tools_facade_role_arn }
        Action    = "kms:Sign"
        Resource  = "*"
      },
      ], var.interceptor_execution_role_arn != "" ? [
      {
        Sid       = "VerifyFromInterceptorOnly"
        Effect    = "Allow"
        Principal = { AWS = var.interceptor_execution_role_arn }
        Action    = ["kms:Verify", "kms:DescribeKey"]
        Resource  = "*"
      }
      ] : [], var.interceptor_lambda_arn != "" ? [
      {
        Sid       = "VerifyFromSharedToolsOnly"
        Effect    = "Allow"
        Principal = { AWS = data.aws_lambda_function.shared_tools[0].role }
        Action    = "kms:Verify"
        Resource  = "*"
      }
      ] : [], var.tools_browser_consumer_role_arn != "" ? [
      {
        Sid       = "VerifyFromBrowserConsumerOnly"
        Effect    = "Allow"
        Principal = { AWS = var.tools_browser_consumer_role_arn }
        Action    = "kms:Verify"
        Resource  = "*"
      }
      ] : [], var.credential_target_url != "" ? [
      {
        Sid       = "VerifyFromBrokerOnly"
        Effect    = "Allow"
        Principal = { AWS = var.credential_broker_role_arn }
        Action    = "kms:Verify"
        Resource  = "*"
      }
    ] : [])
  })
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_kms_alias" "gateway" {
  name          = "alias/${var.kms_key_alias != "" ? var.kms_key_alias : "adp-tools-${var.environment}"}"
  target_key_id = aws_kms_key.gateway.key_id
}

resource "aws_iam_role" "gateway" {
  name = "adp-tools-${var.environment}-gateway"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "bedrock-agentcore.amazonaws.com" }
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.aws_account_id }
        ArnLike      = { "aws:SourceArn" = "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:gateway/adp-tools-*" }
      }
    }]
  })
}

resource "aws_iam_role_policy" "gateway_kms" {
  name = "adp-tools-gateway-kms"
  role = aws_iam_role.gateway.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["kms:Decrypt", "kms:GenerateDataKey", "kms:DescribeKey"]
      Resource = aws_kms_key.gateway.arn
    }]
  })
}

resource "aws_iam_role_policy" "gateway_targets" {
  count = length(local.tool_targets) > 0 ? 1 : 0
  name  = "adp-tools-gateway-targets"
  role  = aws_iam_role.gateway.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = sort(distinct([for target in values(local.tool_targets) : target.lambda_arn]))
    }]
  })
}

resource "aws_iam_role_policy" "gateway_interceptor" {
  count = var.interceptor_lambda_arn != "" ? 1 : 0
  name  = "adp-tools-gateway-interceptor"
  role  = aws_iam_role.gateway.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = var.interceptor_lambda_arn
    }]
  })
}

resource "aws_iam_role_policy" "credential_target" {
  count = var.credential_target_url == "" ? 0 : 1
  name  = "adp-tools-gateway-credential-target"
  role  = aws_iam_role.gateway.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = "execute-api:Invoke"
      Resource = [
        "${var.credential_target_api_arn}/GET/internal/v1/user-credentials",
        "${var.credential_target_api_arn}/POST/internal/v1/proxy-request",
        "${var.credential_target_api_arn}/POST/internal/v1/credential-assume-role",
        "${var.credential_target_api_arn}/POST/internal/v1/credential-materialize",
      ]
    }]
  })
}

resource "aws_iam_role_policy" "credential_broker_verify" {
  count = var.credential_target_url == "" ? 0 : 1
  name  = "adp-tools-credential-broker-verify"
  role  = element(reverse(split("/", var.credential_broker_role_arn)), 0)
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = "kms:Verify", Resource = aws_kms_key.assertion[0].arn
  }] })
}

resource "aws_bedrockagentcore_gateway_target" "credentials" {
  count              = var.credential_target_url == "" ? 0 : 1
  name               = "credentials"
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  credential_provider_configuration {
    gateway_iam_role { service = "execute-api" }
  }
  metadata_configuration {
    allowed_request_headers = ["x-adp-assertion"]
  }
  target_configuration {
    mcp {
      open_api_schema {
        inline_payload {
          payload = replace(file("${path.module}/../schemas/credentials.yaml"), "https://broker.example.invalid", var.credential_target_url)
        }
      }
    }
  }
  lifecycle {
    precondition {
      condition     = var.interceptor_lambda_arn != ""
      error_message = "A verified tools interceptor must be enabled before exposing broker tools."
    }
  }
  depends_on = [aws_bedrockagentcore_resource_policy.gateway, aws_iam_role_policy.credential_target, aws_iam_role_policy.credential_broker_verify]
}

resource "aws_bedrockagentcore_gateway_target" "knowledge" {
  count              = var.knowledge_door_endpoint == "" ? 0 : 1
  name               = "knowledge"
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  credential_provider_configuration {
    gateway_iam_role {}
  }
  target_configuration {
    mcp {
      mcp_server {
        endpoint     = var.knowledge_door_endpoint
        listing_mode = "DYNAMIC"
      }
    }
  }
  private_endpoint {
    managed_vpc_resource {
      vpc_identifier           = var.knowledge_door_vpc_id
      subnet_ids               = var.knowledge_door_subnet_ids
      security_group_ids       = var.knowledge_door_security_group_ids
      endpoint_ip_address_type = "IPV4"
      routing_domain           = var.knowledge_door_routing_domain != "" ? var.knowledge_door_routing_domain : null
    }
  }
  lifecycle {
    precondition {
      condition = (
        var.interceptor_lambda_arn != "" &&
        can(regex("^[A-Za-z0-9.-]+$", var.knowledge_door_routing_domain)) &&
        var.knowledge_door_routing_domain != "" &&
        can(regex("^vpc-[a-f0-9]{8,17}$", var.knowledge_door_vpc_id)) &&
        length(var.knowledge_door_subnet_ids) >= 2 &&
        alltrue([for id in var.knowledge_door_subnet_ids : can(regex("^subnet-[a-f0-9]{8,17}$", id))]) &&
        length(var.knowledge_door_security_group_ids) > 0 &&
        alltrue([for id in var.knowledge_door_security_group_ids : can(regex("^sg-[a-f0-9]{8,17}$", id))])
      )
      error_message = "Knowledge requires an interceptor and a configured private VPC route to Door."
    }
  }
  depends_on = [aws_bedrockagentcore_resource_policy.gateway]
}

resource "aws_bedrockagentcore_gateway" "tools" {
  name            = "adp-tools"
  description     = "ADP tools gateway (${var.environment})"
  role_arn        = aws_iam_role.gateway.arn
  authorizer_type = "AWS_IAM"
  protocol_type   = "MCP"
  kms_key_arn     = aws_kms_key.gateway.arn
  protocol_configuration {
    mcp {
      search_type = "SEMANTIC"
      session_configuration {
        session_timeout_in_seconds = 900
      }
      streaming_configuration {
        enable_response_streaming = true
      }
    }
  }
  dynamic "interceptor_configuration" {
    for_each = var.interceptor_lambda_arn != "" ? [var.interceptor_lambda_arn] : []
    content {
      interception_points = ["REQUEST", "RESPONSE"]
      interceptor {
        lambda {
          arn = interceptor_configuration.value
        }
      }
      input_configuration {
        pass_request_headers = true
      }
    }
  }
  depends_on = [aws_iam_role_policy.gateway_kms]
  lifecycle {
    precondition {
      condition     = (var.cognito_user_pool_id == "") == (var.discovery_url == "")
      error_message = "Supply both existing login inputs together, or leave both empty."
    }
  }
}

locals {
  invocation_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AllowToolsFacade"
        Effect    = "Allow"
        Principal = { AWS = var.tools_facade_role_arn }
        Action    = "bedrock-agentcore:InvokeGateway"
        Resource  = aws_bedrockagentcore_gateway.tools.gateway_arn
      },
      {
        Sid       = "DenyOtherCallers"
        Effect    = "Deny"
        Principal = "*"
        Action    = "bedrock-agentcore:InvokeGateway"
        Resource  = aws_bedrockagentcore_gateway.tools.gateway_arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.tools_facade_role_arn } }
      }
    ]
  })
}

resource "aws_bedrockagentcore_resource_policy" "gateway" {
  # The admitted caller must exist before a policy names it; when this stack owns
  # the façade role the apply must order them.
  depends_on   = [aws_iam_role.facade]
  resource_arn = aws_bedrockagentcore_gateway.tools.gateway_arn
  policy       = local.invocation_policy
}

resource "aws_bedrockagentcore_gateway_target" "tools" {
  for_each           = local.tool_targets
  name               = each.value.name
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  credential_provider_configuration {
    gateway_iam_role {}
  }
  target_configuration {
    mcp {
      lambda {
        lambda_arn = each.value.lambda_arn
        tool_schema {
          dynamic "inline_payload" {
            for_each = lookup(local.lambda_tool_schemas, each.key, [{
              name        = each.value.tool_name
              description = each.value.tool_description
              properties  = each.value.input_properties
            }])
            content {
              name        = inline_payload.value.name
              description = inline_payload.value.description
              input_schema {
                type = "object"
                dynamic "property" {
                  for_each = inline_payload.value.properties
                  content {
                    name        = property.value.name
                    type        = property.value.type
                    description = property.value.description
                    required    = property.value.required
                  }
                }
              }
            }
          }
        }
      }
    }
  }
  lifecycle {
    precondition {
      condition     = !contains(keys(local.shared_tools_targets), each.key) || !contains([for target in var.targets : target.name], each.key)
      error_message = "Shared tools targets cannot be replaced by explicit target inputs."
    }
    precondition {
      condition = !contains(keys(local.shared_tools_targets), each.key) || (
        try(data.aws_lambda_function.shared_tools[0].environment[0].variables["ADP_TOOLS_ASSERTION_KEY_ARN"], "") == try(aws_kms_key.assertion[0].arn, "") &&
        try(data.aws_lambda_function.shared_tools[0].environment[0].variables["ADP_TOOLS_FACADE_ROLE_ARN"], "") == var.tools_facade_role_arn &&
        data.aws_lambda_function.shared_tools[0].role == "arn:aws:iam::${var.aws_account_id}:role/adp-cyber-tools-shared-lambda"
      )
      error_message = "Shared Lambda must verify this gateway signing key and facade role before exposing its tools."
    }
  }
  depends_on = [aws_bedrockagentcore_resource_policy.gateway, aws_iam_role_policy.gateway_targets]
}
