# Operator-owned source-only prerequisites. Profile setup stays in ADP.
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

locals {
  scope_digest = substr(sha256(jsonencode([
    var.selection.tenant_id, var.selection.product_id, var.selection.project_id
  ])), 0, 16)
  role_name   = "ADP-WellArchitected-${local.scope_digest}"
  role_arn    = "arn:aws:iam::${var.selection.account_id}:role/${local.role_name}"
  bucket_arn  = "arn:aws:s3:::${var.selection.source_bucket}"
  profile_arn = "arn:aws:wellarchitected:${var.selection.region}:${var.selection.account_id}:agent-profile/*"
  trust = {
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "wellarchitected.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.selection.account_id }
        ArnLike      = { "aws:SourceArn" = local.profile_arn }
      }
    }]
  }
}

resource "aws_iam_role" "source_reader" {
  name               = local.role_name
  assume_role_policy = jsonencode(local.trust)
  tags = {
    ManagedBy    = "terraform"
    Purpose      = "adp-well-architected-source-review"
    "adp:scope"  = local.scope_digest
    "adp:tenant" = var.selection.tenant_id
  }
}

resource "aws_iam_role_policy" "source_reader" {
  name = "adp-well-architected-versioned-sources"
  role = aws_iam_role.source_reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:GetObjectVersion"]
      Resource = "${local.bucket_arn}/l5/well_architected/work/*"
    }]
  })
}

resource "aws_iam_role_policy" "connection" {
  name = "adp-well-architected-${local.scope_digest}"
  role = var.selection.connection_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ProfileSetupAndDiscovery"
        Effect    = "Allow"
        Action    = ["wellarchitected:CreateAgentProfile", "wellarchitected:ListAgentProfiles"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.selection.region } }
      },
      {
        Sid    = "ProfileReviewAndReadback"
        Effect = "Allow"
        Action = [for operation in [
          "GetAgentProfile", "ListAgentContexts", "DeleteAgentProfile",
          "StartAgentRecommendationGeneration", "GetAgentRecommendationGeneration",
          "ListAgentRecommendationGenerations", "ListAgentRecommendations"
        ] : "wellarchitected:${operation}"]
        Resource  = [local.profile_arn, "${local.profile_arn}/*"]
        Condition = { StringEquals = { "aws:RequestedRegion" = var.selection.region } }
      },
      {
        Sid       = "ReadRecommendationDetails"
        Effect    = "Allow"
        Action    = ["wellarchitected:GetAgentRecommendation"]
        Resource  = "arn:aws:wellarchitected:${var.selection.region}:${var.selection.account_id}:agent-recommendation/*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.selection.region } }
      },
      {
        Sid      = "InspectSelectedSourceRole"
        Effect   = "Allow"
        Action   = ["iam:GetRole", "iam:SimulatePrincipalPolicy"]
        Resource = local.role_arn
      },
      {
        Sid       = "PassSelectedSourceRole"
        Effect    = "Allow"
        Action    = ["iam:PassRole"]
        Resource  = local.role_arn
        Condition = { StringEquals = { "iam:PassedToService" = "wellarchitected.amazonaws.com" } }
      },
      {
        Sid      = "VerifySelectedArchive"
        Effect   = "Allow"
        Action   = ["s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:GetBucketPublicAccessBlock"]
        Resource = local.bucket_arn
      },
      {
        Sid      = "ReadSupportEligibility"
        Effect   = "Allow"
        Action   = ["support:DescribeServices"]
        Resource = "*"
      },
      {
        Sid      = "TagOwnedProfileAtCreation"
        Effect   = "Allow"
        Action   = ["wellarchitected:TagResource"]
        Resource = "arn:aws:wellarchitected:${var.selection.region}:${var.selection.account_id}:agent-profile/adp-wa-*"
        Condition = {
          StringEquals                = { "aws:RequestedRegion" = var.selection.region }
          StringLike                  = { "aws:RequestTag/adp:scope" = "?*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["adp:scope"] }
        }
      }
    ]
  })
}

output "execution_role_arn" { value = aws_iam_role.source_reader.arn }
output "source_bucket" { value = var.selection.source_bucket }
output "connection_policy" { value = aws_iam_role_policy.connection.name }
