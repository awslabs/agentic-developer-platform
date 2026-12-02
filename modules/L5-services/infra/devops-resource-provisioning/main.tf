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
  description = "Exact selection returned by ADP; required to install the immutable reader boundary."
  type = object({
    kind                       = string
    resource_arn               = string
    telemetry_arn              = string
    native_space_id            = string
    diagnostic_access          = bool
    replace_association        = bool
    replacement_association_id = optional(string)
  })
  nullable = false
  validation {
    condition = (
      contains(["lambda", "ecs"], var.workload.kind) &&
      can(regex("^[A-Za-z0-9-]{1,64}$", var.workload.native_space_id)) &&
      (var.workload.replace_association ? can(regex("^[A-Za-z0-9-]{1,255}$", var.workload.replacement_association_id)) : var.workload.replacement_association_id == null) &&
      can(regex("^arn:aws:${var.workload.kind}:${var.aws_region}:${var.aws_account_id}:${var.workload.kind == "lambda" ? "function:[A-Za-z0-9_-]+" : "service/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+"}$", var.workload.resource_arn)) &&
      can(regex("^arn:aws:logs:${var.aws_region}:${var.aws_account_id}:log-group:[^*]+:\\*$", var.workload.telemetry_arn))
    )
    error_message = "Use the exact workload, logs and native space in the selected account and region."
  }
}
locals {
  name       = "adp-devops-reader-${substr(var.reader_scope, 0, 32)}"
  reader_arn = "arn:aws:iam::${var.aws_account_id}:role/${local.name}"
  policy_arn = "arn:aws:iam::${var.aws_account_id}:policy/adp/l5/${local.name}-reads"
  space_arn  = "arn:aws:aidevops:${var.aws_region}:${var.aws_account_id}:agentspace/${var.workload.native_space_id}"
  region     = { StringEquals = { "aws:RequestedRegion" = var.aws_region } }
  reader_actions = merge(
    { "logs:FilterLogEvents" = [var.workload.telemetry_arn] },
    var.workload.kind == "lambda" ? { "lambda:GetFunction" = [var.workload.resource_arn] } : {
      "ecs:DescribeServices"                               = [var.workload.resource_arn],
      "ecs:DescribeClusters"                               = ["arn:aws:ecs:${var.aws_region}:${var.aws_account_id}:cluster/${split("/", var.workload.resource_arn)[1]}"]
    },
    var.workload.diagnostic_access ? { "cloudtrail:LookupEvents" = ["*"] } : {},
    var.workload.diagnostic_access && var.workload.kind == "lambda" ? { "lambda:GetFunctionEventInvokeConfig" = [var.workload.resource_arn] } : {}
  )
  # Keep this document identical to managed_role_spec().policy, including the
  # sole regional condition on CloudTrail's account-wide event-history read.
  reader_statements = [for action in sort(keys(local.reader_actions)) : merge(
    { Effect = "Allow", Action = action, Resource = sort(local.reader_actions[action]) },
    action == "cloudtrail:LookupEvents" ? { Condition = local.region } : {}
  )]
  workload_statements = concat([
    { Effect = "Allow", Action = ["aidevops:GetAgentSpace", "aidevops:ListGoals", "aidevops:ListAssociations", "aidevops:GetAssociation"], Resource = [local.space_arn, "${local.space_arn}/association/*"], Condition = local.region },
    { Effect   = "Allow", Action = var.workload.replace_association ? "aidevops:UpdateAssociation" : "aidevops:AssociateService",
      Resource = var.workload.replace_association ? [local.space_arn, "${local.space_arn}/association/${var.workload.replacement_association_id}"] : [local.space_arn],
    Condition = { StringEquals = { "aws:RequestedRegion" = var.aws_region, "aidevops:ServiceType" = "aws" } } },
    { Effect = "Allow", Action = var.workload.kind == "lambda" ? "lambda:GetFunction" : "ecs:DescribeServices", Resource = var.workload.resource_arn, Condition = local.region },
    { Effect = "Allow", Action = "logs:FilterLogEvents", Resource = var.workload.telemetry_arn, Condition = local.region }
    ], var.workload.kind == "ecs" ? [
    { Effect = "Allow", Action = "ecs:DescribeClusters", Resource = "arn:aws:ecs:${var.aws_region}:${var.aws_account_id}:cluster/${split("/", var.workload.resource_arn)[1]}", Condition = local.region }
    ] : [], var.workload.diagnostic_access ? [
    { Effect = "Allow", Action = "cloudtrail:LookupEvents", Resource = "*", Condition = local.region }
    ] : [], var.workload.diagnostic_access && var.workload.kind == "lambda" ? [
    { Effect = "Allow", Action = "lambda:GetFunctionEventInvokeConfig", Resource = var.workload.resource_arn, Condition = local.region }
  ] : [])
}
# The installer owns the policy document. The setup connection can only attach
# this same immutable read policy to the reader created with it as a boundary.
resource "aws_iam_policy" "reader" {
  name   = "${local.name}-reads"
  path   = "/adp/l5/"
  policy = jsonencode({ Version = "2012-10-17", Statement = local.reader_statements })
}
resource "aws_iam_policy" "connection" {
  name = "${local.name}-setup"
  path = "/adp/l5/"
  policy = jsonencode({ Version = "2012-10-17", Statement = concat([
    { Effect = "Allow", Action = ["iam:GetRole", "iam:ListRolePolicies", "iam:GetRolePolicy", "iam:ListAttachedRolePolicies", "iam:SimulatePrincipalPolicy"], Resource = local.reader_arn },
    { Effect = "Allow", Action = ["iam:GetPolicy", "iam:GetPolicyVersion"], Resource = local.policy_arn },
    {
      Effect = "Allow", Action = "iam:CreateRole", Resource = local.reader_arn,
      Condition = {
        StringEquals                = { "aws:RequestTag/adp:scope" = var.reader_scope, "iam:PermissionsBoundary" = local.policy_arn }
        "ForAllValues:StringEquals" = { "aws:TagKeys" = ["adp:scope"] }
      }
    },
    {
      Effect = "Allow", Action = "iam:TagRole", Resource = local.reader_arn,
      Condition = {
        StringEquals                = { "aws:RequestTag/adp:scope" = var.reader_scope }
        "ForAllValues:StringEquals" = { "aws:TagKeys" = ["adp:scope"] }
      }
    },
    {
      Effect    = "Allow", Action = "iam:AttachRolePolicy", Resource = local.reader_arn,
      Condition = { StringEquals = { "aws:ResourceTag/adp:scope" = var.reader_scope, "iam:PolicyARN" = local.policy_arn } }
    },
    {
      Effect    = "Allow", Action = "iam:PassRole", Resource = local.reader_arn,
      Condition = { StringEquals = { "iam:PassedToService" = "aidevops.amazonaws.com" } }
    },
    {
      Effect    = "Deny", Action = "iam:CreateRole", Resource = local.reader_arn,
      Condition = { StringNotEquals = { "iam:PermissionsBoundary" = local.policy_arn } }
    },
    {
      Effect    = "Deny", Action = "iam:AttachRolePolicy", Resource = local.reader_arn,
      Condition = { StringNotEquals = { "iam:PolicyARN" = local.policy_arn } }
    },
    {
      Effect = "Deny", Resource = local.reader_arn,
      Action = ["iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary", "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:DetachRolePolicy", "iam:UpdateAssumeRolePolicy"]
    },
    {
      Effect = "Deny", Resource = local.policy_arn,
      Action = ["iam:CreatePolicy", "iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion", "iam:DeletePolicyVersion", "iam:DeletePolicy", "iam:TagPolicy", "iam:UntagPolicy"]
    }
  ], local.workload_statements) })
  depends_on = [aws_iam_policy.reader]
}
resource "aws_iam_role_policy_attachment" "connection" {
  role       = var.connection_role_name
  policy_arn = aws_iam_policy.connection.arn
}
output "reader_role_arn" { value = local.reader_arn }
output "reader_permissions_boundary_arn" { value = local.policy_arn }
