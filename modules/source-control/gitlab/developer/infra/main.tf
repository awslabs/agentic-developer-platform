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
variable "flow_engine_role_name" {
  description = "Existing scheduled engine role allowed to read only the selected flow project credentials."
  type        = string
  default     = null
}
variable "flow_project_ids" {
  type    = set(number)
  default = []
  validation {
    condition     = length(setsubtract(var.flow_project_ids, var.project_ids)) == 0 && (length(var.flow_project_ids) == 0 || var.flow_engine_role_name != null)
    error_message = "Flow readers must name an existing engine role and a subset of registered GitLab projects."
  }
}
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
data "aws_iam_role" "flow_engine" {
  count = var.flow_engine_role_name == null ? 0 : 1
  name  = var.flow_engine_role_name
}

resource "aws_secretsmanager_secret" "project" {
  for_each                = toset([for id in var.project_ids : tostring(id)])
  name                    = "adp/${var.environment}/gitlab-developer/project-${each.key}"
  recovery_window_in_days = 30
  tags                    = { Module = "gitlab", Environment = var.environment, Purpose = "product-developer" }
}

# No secret values in Terraform. Only the gateway, registered flow engine and reviewed setup operators
# may read these credentials; shared worker IAM never grants cross-project reads.
resource "aws_secretsmanager_secret_policy" "project" {
  for_each   = aws_secretsmanager_secret.project
  secret_arn = each.value.arn
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Deny", Principal = "*", Action = "secretsmanager:GetSecretValue", Resource = "*",
    Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat([data.aws_iam_role.gateway.arn], sort(tolist(var.operator_role_arns)), contains(var.flow_project_ids, tonumber(each.key)) ? [data.aws_iam_role.flow_engine[0].arn] : []) } } },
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

resource "aws_iam_role_policy" "flow_engine" {
  count = length(var.flow_project_ids) == 0 ? 0 : 1
  role  = data.aws_iam_role.flow_engine[0].name
  name  = "adp-${var.environment}-gitlab-flow-projects"
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "secretsmanager:GetSecretValue",
    Resource = [for id in sort([for id in var.flow_project_ids : tostring(id)]) : aws_secretsmanager_secret.project[id].arn] },
    { Effect = "Allow", Action = "ssm:GetParameter",
    Resource = "arn:aws:ssm:${var.aws_region}:${var.account_id}:parameter/adp/${var.environment}/gateway/model-root-bindings" }
  ] })
}

output "project_secret_arns" { value = { for id, secret in aws_secretsmanager_secret.project : id => secret.arn } }
