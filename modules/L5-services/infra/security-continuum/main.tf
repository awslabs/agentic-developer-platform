terraform {
  required_version = ">= 1.10"
  backend "s3" {}
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

provider "aws" {
  region              = var.selection.region
  allowed_account_ids = [var.selection.account_id]
}

variable "selection" {
  type = object({
    account_id             = string
    region                 = string
    tenant_id              = string
    product_id             = string
    project_id             = string
    source_connection_id   = string
    connection_role_name   = string
    source_bucket          = string
    external_id            = string
    connection_policy_mode = optional(string, "inline")
  })
  validation {
    condition     = can(regex("^[0-9]{12}$", var.selection.account_id)) && contains(["us-east-1", "us-west-2"], var.selection.region) && can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.selection.source_bucket)) && can(regex("^[A-Za-z0-9_+=,.@-]{1,64}$", var.selection.connection_role_name)) && length(var.selection.external_id) >= 32
    error_message = "Select one supported account/Region, existing Product bucket and connection role, and a dedicated external ID of at least 32 characters."
  }
  validation {
    condition     = contains(["inline", "managed"], var.selection.connection_policy_mode)
    error_message = "Select inline or managed for the Product connection policy."
  }
}

locals {
  scope         = sha256("${var.selection.tenant_id}:${var.selection.product_id}:${var.selection.project_id}")
  name          = "ADP-Continuum-${substr(local.scope, 0, 16)}"
  bucket        = "arn:aws:s3:::${var.selection.source_bucket}"
  source_prefix = "continuum/source/${local.scope}/"
  regional      = "arn:aws:continuum:${var.selection.region}:${var.selection.account_id}"
  region        = { StringEquals = { "aws:RequestedRegion" = var.selection.region } }
}

resource "aws_iam_role" "integration" {
  name = local.name
  path = "/continuum/integrations/"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "continuum.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "sts:ExternalId" = var.selection.external_id } }
    }]
  })
  tags = { ManagedBy = "ADP", Purpose = "continuum-product-source", "adp:scope" = local.scope }
}

resource "aws_iam_role_policy" "integration" {
  name = "continuum-product-source"
  role = aws_iam_role.integration.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetBucketLocation"], Resource = local.bucket },
      # CreateIntegration validates this exact bucket with an unprefixed list.
      # Object access below still permits only this Product's source and patches.
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = local.bucket },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = "${local.bucket}/${local.source_prefix}*" },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"], Resource = "${local.bucket}/continuum-patches/*" }
    ]
  })
}

locals {
  connection_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["continuum:CreateEnvironment", "continuum:ListEnvironments"], Resource = "*", Condition = local.region },
      { Effect = "Allow", Action = ["continuum:GetIntegration"], Resource = "${local.regional}:integrations/*", Condition = local.region },
      { Effect = "Allow", Action = ["continuum:GetEnvironment", "continuum:GetCodeScan", "continuum:ListCodeScans", "continuum:ListCodeFindings", "continuum:GetCodeFinding", "continuum:ListCodeIssues", "continuum:GetCodeIssue", "continuum:ListCodeIssueArtifacts", "continuum:GetCodeIssueArtifact"], Resource = ["${local.regional}:environments/*"], Condition = local.region },
      { Effect = "Allow", Action = ["s3:PutObject", "s3:GetObject", "s3:GetObjectVersion"], Resource = "${local.bucket}/${local.source_prefix}*" },
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = local.bucket, Condition = { StringLike = { "s3:prefix" = "${local.source_prefix}*" } } }
    ]
  })
}

# Existing source installations retain their inline policy and state identity.
# Managed mode is explicit; switching an installed inline policy would require
# a separately reviewed migration because the source driver rejects deletions.
moved {
  from = aws_iam_role_policy.connection
  to   = aws_iam_role_policy.connection[0]
}

resource "aws_iam_role_policy" "connection" {
  count  = var.selection.connection_policy_mode == "inline" ? 1 : 0
  name   = "adp-continuum-${substr(local.scope, 0, 16)}"
  role   = var.selection.connection_role_name
  policy = local.connection_policy
}

resource "aws_iam_policy" "connection" {
  count  = var.selection.connection_policy_mode == "managed" ? 1 : 0
  name   = "adp-continuum-${substr(local.scope, 0, 16)}"
  path   = "/adp/l5/"
  policy = local.connection_policy
  tags   = { ManagedBy = "ADP", Purpose = "continuum-product-connection", "adp:scope" = local.scope }
}

resource "aws_iam_role_policy_attachment" "connection" {
  count      = var.selection.connection_policy_mode == "managed" ? 1 : 0
  role       = var.selection.connection_role_name
  policy_arn = aws_iam_policy.connection[0].arn
}

output "integration_role_arn" { value = aws_iam_role.integration.arn }
output "integration_name" { value = local.name }
output "source_prefix" { value = local.source_prefix }
