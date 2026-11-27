# Privileged Insights bootstrap, composed by the existing automation state owner.
# No backend or provider configuration: inherit the verified operator's providers.
terraform {
  required_version = ">= 1.7.0"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

variable "name_prefix" { type = string }
variable "environment" { type = string }
variable "aws_region" { type = string }
variable "cluster_name" { type = string }
variable "repository" {
  type = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.repository))
    error_message = "Specify one exact GitHub repository."
  }
}

data "aws_caller_identity" "current" {}
data "aws_iam_openid_connect_provider" "github" {
  arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:oidc-provider/token.actions.githubusercontent.com"
}

output "deployment_role_arns" {
  description = "Protected automation identities for the caller's immutable-role deny list."
  value       = [for role in aws_iam_role.insights_deployment : role.arn]
}
