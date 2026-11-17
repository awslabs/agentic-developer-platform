# Installation prerequisite only. The ADP consent/worker flow creates the reader
# and native association; Terraform never creates or adopts either resource.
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
    error_message = "Select the verified account."
  }
}
variable "aws_region" { type = string }
variable "connection_role_name" { type = string }
variable "reader_scope" {
  type = string
  validation {
    condition     = can(regex("^[a-f0-9]{64}$", var.reader_scope))
    error_message = "Use the managed role scope returned by the ADP selection API."
  }
}
locals {
  name       = "adp-devops-reader-${substr(var.reader_scope, 0, 32)}"
  reader_arn = "arn:aws:iam::${var.aws_account_id}:role/${local.name}"
}
resource "aws_iam_policy" "connection" {
  name = "${local.name}-setup"
  path = "/adp/l5/"
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["iam:GetRole", "iam:ListRolePolicies", "iam:GetRolePolicy", "iam:ListAttachedRolePolicies", "iam:SimulatePrincipalPolicy"], Resource = local.reader_arn },
    {
      Effect = "Allow", Action = ["iam:CreateRole", "iam:TagRole"], Resource = local.reader_arn,
      Condition = {
        StringEquals                = { "aws:RequestTag/adp:scope" = var.reader_scope }
        "ForAllValues:StringEquals" = { "aws:TagKeys" = ["adp:scope"] }
      }
    },
    {
      Effect    = "Allow", Action = "iam:PutRolePolicy", Resource = local.reader_arn,
      Condition = { StringEquals = { "aws:ResourceTag/adp:scope" = var.reader_scope } }
    },
    {
      Effect    = "Allow", Action = "iam:PassRole", Resource = local.reader_arn,
      Condition = { StringEquals = { "iam:PassedToService" = "aidevops.amazonaws.com" } }
    }
  ] })
}
resource "aws_iam_role_policy_attachment" "connection" {
  role       = var.connection_role_name
  policy_arn = aws_iam_policy.connection.arn
}
output "reader_role_arn" { value = local.reader_arn }
