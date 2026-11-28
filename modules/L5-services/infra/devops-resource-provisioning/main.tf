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
variable "workload" {
  description = "Exact selection returned by ADP; null preserves existing IAM-only prerequisites."
  type = object({
    kind                = string
    resource_arn        = string
    telemetry_arn       = string
    native_space_id     = string
    diagnostic_access   = bool
    replace_association = bool
  })
  default = null
  validation {
    condition = var.workload == null ? true : (
      contains(["lambda", "ecs"], var.workload.kind) &&
      can(regex("^[A-Za-z0-9-]{1,64}$", var.workload.native_space_id)) &&
      can(regex("^arn:aws:${var.workload.kind}:${var.aws_region}:${var.aws_account_id}:${var.workload.kind == "lambda" ? "function:[A-Za-z0-9_-]+" : "service/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+"}$", var.workload.resource_arn)) &&
      can(regex("^arn:aws:logs:${var.aws_region}:${var.aws_account_id}:log-group:[^*]+:\\*$", var.workload.telemetry_arn))
    )
    error_message = "Use the exact workload, logs and native space in the selected account and region."
  }
}
locals {
  name       = "adp-devops-reader-${substr(var.reader_scope, 0, 32)}"
  reader_arn = "arn:aws:iam::${var.aws_account_id}:role/${local.name}"
  space_arn  = var.workload == null ? "" : "arn:aws:aidevops:${var.aws_region}:${var.aws_account_id}:agentspace/${var.workload.native_space_id}"
  region     = { StringEquals = { "aws:RequestedRegion" = var.aws_region } }
  workload_statements = jsondecode(var.workload == null ? "[]" : jsonencode(concat([
    { Effect = "Allow", Action = ["aidevops:GetAgentSpace", "aidevops:ListGoals", "aidevops:ListAssociations", "aidevops:GetAssociation"], Resource = [local.space_arn, "${local.space_arn}/association/*"], Condition = local.region },
    { Effect = "Allow", Action = var.workload.replace_association ? "aidevops:UpdateAssociation" : "aidevops:AssociateService", Resource = local.space_arn,
    Condition = { StringEquals = { "aws:RequestedRegion" = var.aws_region, "aidevops:ServiceType" = "aws" } } },
    { Effect = "Allow", Action = var.workload.kind == "lambda" ? "lambda:GetFunction" : "ecs:DescribeServices", Resource = var.workload.resource_arn, Condition = local.region },
    { Effect = "Allow", Action = "logs:FilterLogEvents", Resource = var.workload.telemetry_arn, Condition = local.region }
    ], var.workload.kind == "ecs" ? [
    { Effect = "Allow", Action = "ecs:DescribeClusters", Resource = "arn:aws:ecs:${var.aws_region}:${var.aws_account_id}:cluster/${split("/", var.workload.resource_arn)[1]}", Condition = local.region }
    ] : [], var.workload.diagnostic_access ? [
    { Effect = "Allow", Action = "cloudtrail:LookupEvents", Resource = "*", Condition = local.region }
    ] : [], var.workload.diagnostic_access && var.workload.kind == "lambda" ? [
    { Effect = "Allow", Action = "lambda:GetFunctionEventInvokeConfig", Resource = var.workload.resource_arn, Condition = local.region }
  ] : [])))
}
resource "aws_iam_policy" "connection" {
  name = "${local.name}-setup"
  path = "/adp/l5/"
  policy = jsonencode({ Version = "2012-10-17", Statement = concat([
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
  ], local.workload_statements) })
}
resource "aws_iam_role_policy_attachment" "connection" {
  role       = var.connection_role_name
  policy_arn = aws_iam_policy.connection.arn
}
output "reader_role_arn" { value = local.reader_arn }
