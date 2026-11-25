# Settings belong to the app; existing automation state remains their owner.
terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}
variable "environment" { type = string }
variable "aws_region" { type = string }
variable "account_id" { type = string }
variable "repository" { type = string }
variable "configurations" {
  type = map(object({
    role_arn = string
    values   = map(string)
  }))
  default = {}
  validation {
    condition     = alltrue([for key in keys(var.configurations) : contains(["superplane-build", "superplane-deploy", "superplane-infra"], key)])
    error_message = "Only the existing Superplane workflow profiles are supported."
  }
}
resource "aws_ssm_parameter" "configuration" {
  for_each    = var.configurations
  name        = "/adp/${var.environment}/superplane/workflow-config/${each.key}"
  description = "Non-secret configuration for the existing ${each.key} OIDC workflow."
  type        = "String"
  value = jsonencode({
    schema_version = 1
    profile        = each.key
    environment    = var.environment
    account_id     = var.account_id
    region         = var.aws_region
    repository     = var.repository
    role_arn       = each.value.role_arn
    values         = each.value.values
  })
}
resource "aws_iam_role_policy" "configuration_read" {
  for_each = var.configurations
  name     = "${each.key}-workflow-config-read"
  role     = element(reverse(split("/", each.value.role_arn)), 0)
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = ["ssm:GetParameter"], Resource = aws_ssm_parameter.configuration[each.key].arn
  }] })
}
output "parameters" { value = { for key, item in aws_ssm_parameter.configuration : key => item.name } }
