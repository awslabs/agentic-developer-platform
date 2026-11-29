# Installation only. Native assets and one-time triggers remain Product API work.
terraform {
  required_version = ">= 1.10"
  required_providers { aws = { source = "hashicorp/aws", version = "~> 6.0" } }
  backend "s3" {}
}
provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.aws_account_id]
}
variable "aws_account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "Select the verified AWS account."
  }
}
variable "aws_region" { type = string }
variable "connection_role_name" { type = string }
variable "agent_space_id" {
  type = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{1,128}$", var.agent_space_id))
    error_message = "Select the exact Product-bound Agent Space."
  }
}
locals {
  scope = substr(sha256("${var.aws_account_id}:${var.aws_region}:${var.agent_space_id}"), 0, 24)
  space = "arn:aws:aidevops:${var.aws_region}:${var.aws_account_id}:agentspace/${var.agent_space_id}"
}
resource "aws_iam_policy" "connection" {
  name = "adp-devops-review-${local.scope}"
  path = "/adp/l5/"
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow"
    Action = [
      "aidevops:GetAgentSpace", "aidevops:CreateAsset", "aidevops:GetAsset", "aidevops:GetAssetFile", "aidevops:ListAssets",
      "aidevops:CreateTrigger", "aidevops:GetTrigger", "aidevops:ListTriggers", "aidevops:UpdateTrigger",
      "aidevops:ListBacklogTasks", "aidevops:GetBacklogTask", "aidevops:ListExecutions", "aidevops:ListJournalRecords",
      "aidevops:ListRecommendations", "aidevops:GetRecommendation"
    ]
    Resource  = local.space
    Condition = { StringEquals = { "aws:RequestedRegion" = var.aws_region } }
  }] })
}
resource "aws_iam_role_policy_attachment" "connection" {
  role       = var.connection_role_name
  policy_arn = aws_iam_policy.connection.arn
}
output "connection_policy_arn" { value = aws_iam_policy.connection.arn }
