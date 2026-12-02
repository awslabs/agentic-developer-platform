terraform {
  required_version = ">= 1.14"
  backend "s3" {}
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
  }
}

variable "account_id" { type = string }
variable "aws_region" { type = string }
variable "environment" { type = string }
variable "run_nonce" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{16}$", var.run_nonce))
    error_message = "Use the existing Wave2 ledger nonce."
  }
}
variable "source_sha" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.source_sha))
    error_message = "Pin the actual selected source commit."
  }
}
variable "container_only" {
  type    = bool
  default = true
}
variable "lambda_zip" { type = string }
variable "lambda_zip_sha256" { type = string }
variable "instance" { type = string }
variable "project_id" { type = number }
variable "human_id" { type = number }
variable "issue_iid" { type = number }
variable "expires_at" { type = number }
variable "control_endpoint" { type = string }
variable "queue_url" { type = string }
variable "queue_arn" { type = string }
variable "webhook_token" {
  type      = string
  sensitive = true
  validation {
    condition     = length(var.webhook_token) >= 43
    error_message = "A fresh unpredictable project token is required."
  }
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.account_id]
}

locals {
  name         = "adp-${var.environment}-glq-${var.run_nonce}"
  count        = var.container_only ? 0 : 1
  role_arn     = "arn:aws:iam::${var.account_id}:role/${local.name}"
  boundary_arn = "arn:aws:iam::${var.account_id}:policy/${local.name}"
  api_id       = try(regex("^https://([a-z0-9]+)\\.execute-api\\.${var.aws_region}\\.amazonaws\\.com/${var.environment}/internal/v1/agent$", var.control_endpoint)[0], "")
  root_arn     = "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${local.api_id}/${var.environment}/POST/internal/v1/agent/roots/admit"
  tags         = { AdpFixtureRun = var.run_nonce, SourceCommit = var.source_sha, Purpose = "gitlab-qualification" }
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = aws_secretsmanager_secret.webhook.arn },
      { Effect = "Allow", Action = "sqs:SendMessage", Resource = var.queue_arn },
      { Effect = "Allow", Action = "execute-api:Invoke", Resource = local.root_arn },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"],
      Resource = "arn:aws:logs:${var.aws_region}:${var.account_id}:log-group:/aws/lambda/${local.name}:log-stream:*" }
    ]
  })
}

# Bootstrap only this empty container. Its provider-assigned ARN then becomes
# known in the full saved plan, including both exact IAM policy documents.
resource "aws_secretsmanager_secret" "webhook" {
  name                    = "adp/${var.environment}/qualification/${var.run_nonce}/gitlab-webhook"
  recovery_window_in_days = 7
  tags                    = local.tags
  lifecycle {
    precondition {
      condition = local.api_id != "" && can(regex("^arn:aws:sqs:${var.aws_region}:${var.account_id}:adp-.*-w2-fixture-.*\\.fifo$", var.queue_arn)) && (
        var.queue_url == "https://sqs.${var.aws_region}.amazonaws.com/${var.account_id}/${split(":", var.queue_arn)[5]}"
      )
      error_message = "Producer inputs must name the same account's exact fixture edge and FIFO."
    }
    precondition {
      condition     = filesha256(var.lambda_zip) == var.lambda_zip_sha256
      error_message = "Reviewed producer package changed."
    }
  }
}

resource "aws_secretsmanager_secret_version" "webhook" {
  count         = local.count
  secret_id     = aws_secretsmanager_secret.webhook.id
  secret_string = jsonencode([{ instance = var.instance, project_id = var.project_id, token = var.webhook_token }])
}

resource "aws_iam_policy" "boundary" {
  count  = local.count
  name   = local.name
  policy = local.policy
  tags   = local.tags
}

resource "aws_iam_role" "producer" {
  count                = local.count
  name                 = local.name
  permissions_boundary = local.boundary_arn
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }
  ] })
  tags       = local.tags
  depends_on = [aws_iam_policy.boundary]
}

resource "aws_iam_role_policy" "producer" {
  count      = local.count
  name       = "fixture"
  role       = local.name
  policy     = local.policy
  depends_on = [aws_iam_role.producer]
}

resource "aws_cloudwatch_log_group" "producer" {
  count             = local.count
  name              = "/aws/lambda/${local.name}"
  retention_in_days = 7
  tags              = local.tags
}

resource "aws_lambda_function" "producer" {
  count                          = local.count
  function_name                  = local.name
  role                           = local.role_arn
  filename                       = var.lambda_zip
  source_code_hash               = filebase64sha256(var.lambda_zip)
  runtime                        = "python3.12"
  handler                        = "fixture_handler.handler"
  timeout                        = 30
  memory_size                    = 256
  reserved_concurrent_executions = 1
  environment {
    variables = {
      ADP_GITLAB_MODEL_POLICY_ENABLED = "true"
      ADP_AGENT_CONTROL_ENDPOINT      = var.control_endpoint
      SUBMIT_QUEUE_URL                = var.queue_url
      GITLAB_WEBHOOK_SECRET_ARN       = aws_secretsmanager_secret.webhook.arn
      ENVIRONMENT                     = var.environment
      FIXTURE_PROJECT_ID              = tostring(var.project_id)
      FIXTURE_HUMAN_ID                = tostring(var.human_id)
      FIXTURE_ISSUE_IID               = tostring(var.issue_iid)
      FIXTURE_EXPIRES_AT              = tostring(var.expires_at)
      FIXTURE_NOTE_MARKER             = "<!-- adp-qualification:${var.run_nonce} -->"
    }
  }
  tags       = local.tags
  depends_on = [aws_iam_role_policy.producer, aws_cloudwatch_log_group.producer, aws_secretsmanager_secret_version.webhook]
}

resource "aws_api_gateway_rest_api" "producer" {
  count = local.count
  name  = local.name
  body = jsonencode({
    openapi = "3.0.1"
    info    = { title = local.name, version = "1" }
    paths = { "/gitlab" = { post = {
      responses = { "200" = { description = "Native project token authentication is performed by the unchanged GitLab handler" } }
      "x-amazon-apigateway-integration" = {
        type = "aws_proxy", httpMethod = "POST",
        uri  = "arn:aws:apigateway:${var.aws_region}:lambda:path/2015-03-31/functions/${aws_lambda_function.producer[0].arn}/invocations"
      }
    } } }
  })
  endpoint_configuration { types = ["REGIONAL"] }
  tags = local.tags
}

resource "aws_lambda_permission" "producer" {
  count          = local.count
  statement_id   = "FixtureApiOnly"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.producer[0].function_name
  principal      = "apigateway.amazonaws.com"
  source_arn     = "${aws_api_gateway_rest_api.producer[0].execution_arn}/${var.environment}/POST/gitlab"
  source_account = var.account_id
}

resource "aws_api_gateway_deployment" "producer" {
  count       = local.count
  rest_api_id = aws_api_gateway_rest_api.producer[0].id
  triggers    = { routes = sha256(aws_api_gateway_rest_api.producer[0].body) }
  lifecycle { create_before_destroy = true }
}

resource "aws_api_gateway_stage" "producer" {
  count         = local.count
  rest_api_id   = aws_api_gateway_rest_api.producer[0].id
  deployment_id = aws_api_gateway_deployment.producer[0].id
  stage_name    = var.environment
  tags          = local.tags
}

output "ownership" {
  value = {
    account_id            = var.account_id, region = var.aws_region, environment = var.environment,
    run_nonce             = var.run_nonce, source_sha = var.source_sha,
    secret_arn            = aws_secretsmanager_secret.webhook.arn,
    producer_role_arn     = var.container_only ? null : local.role_arn,
    producer_function_arn = try(aws_lambda_function.producer[0].arn, null),
    webhook_url           = try("${aws_api_gateway_stage.producer[0].invoke_url}/gitlab", null)
  }
}
