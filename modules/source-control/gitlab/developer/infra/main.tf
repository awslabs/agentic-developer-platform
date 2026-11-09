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
variable "operator_role_arns" { type = set(string) }
variable "project_ids" {
  type = set(number)
  validation {
    condition     = alltrue([for id in var.project_ids : id > 0 && floor(id) == id])
    error_message = "Use immutable numeric GitLab project IDs."
  }
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.account_id]
}

data "aws_iam_role" "gateway" { name = var.gateway_role_name }
data "aws_iam_role" "home" { name = var.home_reconciler_role_name }

resource "aws_secretsmanager_secret" "project" {
  for_each                = toset([for id in var.project_ids : tostring(id)])
  name                    = "adp/${var.environment}/gitlab-developer/project-${each.key}"
  recovery_window_in_days = 30
  tags                    = { Module = "gitlab", Environment = var.environment, Purpose = "product-developer" }
}

# No secret values in Terraform. Only the gateway and reviewed setup operators
# may read these credentials; shared worker IAM never grants cross-project reads.
resource "aws_secretsmanager_secret_policy" "project" {
  for_each   = aws_secretsmanager_secret.project
  secret_arn = each.value.arn
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Deny", Principal = "*", Action = "secretsmanager:GetSecretValue", Resource = "*",
    Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([data.aws_iam_role.gateway.arn], sort(tolist(var.operator_role_arns))) } } },
    { Effect = "Deny", Principal = "*", Action = ["secretsmanager:PutSecretValue", "secretsmanager:UpdateSecretVersionStage"], Resource = "*",
    Condition = { ArnNotEquals = { "aws:PrincipalArn" = sort(tolist(var.operator_role_arns)) } } }
  ] })
}

resource "aws_iam_role_policy" "gateway" {
  role = data.aws_iam_role.gateway.name
  name = "adp-${var.environment}-gitlab-developer-projects"
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = [for secret in aws_secretsmanager_secret.project : secret.arn] }
  ] })
}
resource "aws_iam_role_policy" "home_registration" {
  name = "gitlab-developer-registration"
  role = data.aws_iam_role.home.name
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "ssm:GetParameter",
    Resource = "arn:aws:ssm:${var.aws_region}:${var.account_id}:parameter/adp/${var.environment}/gateway/model-root-bindings" }
  ] })
}

output "project_secret_arns" { value = { for id, secret in aws_secretsmanager_secret.project : id => secret.arn } }
