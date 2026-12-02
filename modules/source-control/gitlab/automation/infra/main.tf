terraform {
  required_version = ">= 1.9"
  backend "s3" {}
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
  }
}

variable "account_id" { type = string }
variable "aws_region" { type = string }
variable "environment" { type = string }
variable "gateway_role_name" { type = string }
variable "home_reconciler_role_name" { type = string }
variable "flow_engine_role_name" { type = string }
variable "webhook_role_name" { type = string }
variable "gitlab_instance" {
  type = string
  validation {
    condition     = can(regex("^https://[^?#@]+[^/]$", var.gitlab_instance))
    error_message = "Use the canonical HTTPS GitLab instance without credentials, query or trailing slash."
  }
}
variable "webhook_url" {
  type = string
  validation {
    condition     = can(regex("^https://[^?#@]+/gitlab$", var.webhook_url))
    error_message = "Use the deployed HTTPS GitLab webhook ingress endpoint."
  }
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.account_id]
}

data "aws_iam_role" "gateway" { name = var.gateway_role_name }
data "aws_iam_role" "home" { name = var.home_reconciler_role_name }
data "aws_iam_role" "engine" { name = var.flow_engine_role_name }
data "aws_iam_role" "webhook" { name = var.webhook_role_name }
data "aws_secretsmanager_secret" "admin" { name = "adp/${var.environment}/gitlab-admin-token" }

locals {
  name        = "adp-${var.environment}-gitlab-automation"
  secrets     = "arn:aws:secretsmanager:${var.aws_region}:${var.account_id}:secret:adp/${var.environment}/gitlab-automation/project-*"
  readers     = [data.aws_iam_role.gateway.arn, data.aws_iam_role.home.arn, data.aws_iam_role.engine.arn]
  table_roles = concat(local.readers, [data.aws_iam_role.webhook.arn])
  table_arn   = "arn:aws:dynamodb:${var.aws_region}:${var.account_id}:table/adp-${var.environment}-gitlab-automation"
}

resource "aws_dynamodb_table" "repositories" {
  name         = local.name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"
  attribute {
    name = "id"
    type = "S"
  }
  server_side_encryption { enabled = true }
  point_in_time_recovery { enabled = true }
  deletion_protection_enabled = true
  tags                        = { Module = "gitlab", Environment = var.environment, Purpose = "product-automation" }
}

# Leases are checked by consumers, not a DynamoDB TTL: ownership tombstones must
# survive disablement so an adopted static registration cannot reappear.
resource "aws_dynamodb_resource_policy" "repositories" {
  resource_arn = aws_dynamodb_table.repositories.arn
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect   = "Deny", Principal = "*", Action = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"],
      Resource = local.table_arn,
    Condition = { ArnNotEquals = { "aws:PrincipalArn" = data.aws_iam_role.home.arn } } },
    { Effect   = "Deny", Principal = "*", Action = ["dynamodb:GetItem", "dynamodb:Scan", "dynamodb:Query", "dynamodb:BatchGetItem"],
      Resource = local.table_arn,
    Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.table_roles } } }
  ] })
}

resource "aws_iam_role_policy" "reconciler" {
  name = local.name
  role = data.aws_iam_role.home.name
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem", "dynamodb:UpdateItem"], Resource = local.table_arn },
    { Effect = "Allow", Action = ["secretsmanager:CreateSecret", "secretsmanager:TagResource"], Resource = local.secrets,
    Condition = { StringEquals = { "aws:RequestTag/Module" = "gitlab", "aws:RequestTag/Purpose" = "product-automation" } } },
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:PutResourcePolicy"], Resource = local.secrets,
    Condition = { StringEquals = { "aws:ResourceTag/Module" = "gitlab", "aws:ResourceTag/Purpose" = "product-automation" } } },
    # An absent container has no resource tags. Its metadata lookup must reach
    # ResourceNotFound so the worker can create it with the required tags.
    { Effect = "Allow", Action = "secretsmanager:DescribeSecret", Resource = local.secrets },
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue"], Resource = data.aws_secretsmanager_secret.admin.arn }
  ] })
}

resource "aws_iam_role_policy" "reader" {
  for_each = { gateway = data.aws_iam_role.gateway.name, engine = data.aws_iam_role.engine.name }
  name     = local.name
  role     = each.value
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "dynamodb:Scan", Resource = local.table_arn },
    { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = local.secrets,
    Condition = { StringEquals = { "aws:ResourceTag/Module" = "gitlab", "aws:ResourceTag/Purpose" = "product-automation" } } }
  ] })
}

resource "aws_iam_role_policy" "webhook" {
  name = local.name
  role = data.aws_iam_role.webhook.name
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "dynamodb:GetItem", Resource = local.table_arn }
  ] })
}

output "runtime_config_map" {
  description = "Merge into the GitLab-owned adp-gitlab-runtime ConfigMap after reviewed source deployment. Contains no credentials."
  value = {
    FEATURE_GITLAB_ENABLED                   = "true"
    ADP_GITLAB_AUTOMATION_TABLE              = aws_dynamodb_table.repositories.name
    ADP_GITLAB_AUTOMATION_INSTANCE           = var.gitlab_instance
    ADP_GITLAB_AUTOMATION_WEBHOOK_URL        = var.webhook_url
    ADP_GITLAB_AUTOMATION_PRODUCER_ROLE      = data.aws_iam_role.webhook.arn
    ADP_GITLAB_AUTOMATION_WRITER_ROLE        = data.aws_iam_role.home.arn
    ADP_GITLAB_AUTOMATION_CREDENTIAL_READERS = jsonencode(sort(local.readers))
    ADP_GITLAB_NATIVE_CREDENTIAL_READERS     = jsonencode(sort([data.aws_iam_role.gateway.arn, data.aws_iam_role.home.arn]))
  }
}

output "webhook_configuration" {
  value = { gitlab_automation_table = aws_dynamodb_table.repositories.name, gitlab_automation_instance = var.gitlab_instance }
}
output "gateway_configuration" {
  value = { gitlab_automation_table = aws_dynamodb_table.repositories.name }
}
