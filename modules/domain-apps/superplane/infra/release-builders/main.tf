# Explicit app-owned root. Never discovered by platform CodeBuild enrollment.
terraform {
  required_version = ">= 1.9, < 2.0"
  backend "s3" {}
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
}

variable "enabled" {
  type    = bool
  default = false
}
variable "account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "Supply the reviewed AWS account ID."
  }
}
variable "region" {
  type = string
  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]+-[0-9]+$", var.region))
    error_message = "Supply the reviewed commercial AWS region."
  }
}
variable "environment" {
  type = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,19}$", var.environment))
    error_message = "Supply a bounded environment name."
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
}

locals {
  selected  = var.enabled ? toset(["executor", "skypilot"]) : toset([])
  bucket    = "adp-terraform-state-${var.account_id}"
  projects  = { for component in local.selected : component => "adp-${var.environment}-superplane-release-${component}" }
  repo_arns = { for component in local.selected : component => "arn:aws:ecr:${var.region}:${var.account_id}:repository/adp-superplane-${component}" }
  log_arns  = { for component, name in local.projects : component => "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/codebuild/${name}" }
  tags      = { "superplane-component" = "release-builders", "Environment" = var.environment }
  build_policy = { for component, project in local.projects : component => jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "OwnBuildLogs", Effect = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [local.log_arns[component], "${local.log_arns[component]}:*"]
      },
      {
        Sid      = "BuildSourceRead", Effect = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = ["arn:aws:s3:::${local.bucket}/codebuild/src/${project}/*"]
      },
      {
        Sid    = "EcrAuth", Effect = "Allow"
        Action = ["ecr:GetAuthorizationToken"], Resource = ["*"]
      },
      {
        Sid      = "OwnEcrRepository", Effect = "Allow"
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload", "ecr:DescribeImages", "ecr:DescribeRepositories", "ecr:GetDownloadUrlForLayer", "ecr:InitiateLayerUpload", "ecr:ListImages", "ecr:PutImage", "ecr:UploadLayerPart"]
        Resource = [local.repo_arns[component]]
      }
      ], component == "skypilot" ? [{
        Sid      = "MaintainedBaseRead", Effect = "Allow"
        Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
        Resource = ["arn:aws:ecr:${var.region}:${var.account_id}:repository/adp-dev-agent-context-deepwiki"]
    }] : [])
  }) }
}

resource "aws_cloudwatch_log_group" "build" {
  for_each          = local.selected
  name              = "/aws/codebuild/${local.projects[each.key]}"
  retention_in_days = 90
  tags              = local.tags
}
resource "aws_iam_policy" "boundary" {
  for_each = local.selected
  name     = "adp-${var.environment}-superplane-release-${each.key}-build-boundary"
  policy   = local.build_policy[each.key]
  tags     = local.tags
}
resource "aws_iam_role" "build" {
  for_each = local.selected
  name     = "adp-${var.environment}-codebuild-superplane-release-${each.key}"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Allow", Principal = { Service = "codebuild.amazonaws.com" }, Action = "sts:AssumeRole"
    Condition = { StringEquals = { "aws:SourceAccount" = var.account_id, "aws:SourceArn" = "arn:aws:codebuild:${var.region}:${var.account_id}:project/${local.projects[each.key]}" } }
  }] })
  permissions_boundary = aws_iam_policy.boundary[each.key].arn
  tags                 = local.tags
}
resource "aws_iam_role_policy" "build" {
  for_each = local.selected
  name     = "build-scope"
  role     = aws_iam_role.build[each.key].id
  policy   = local.build_policy[each.key]
}
resource "aws_codebuild_project" "build" {
  for_each       = local.selected
  name           = local.projects[each.key]
  service_role   = aws_iam_role.build[each.key].arn
  build_timeout  = 120
  queued_timeout = 480
  artifacts { type = "NO_ARTIFACTS" }
  source {
    type      = "S3"
    location  = "${local.bucket}/codebuild/src/${local.projects[each.key]}/explicit-source-required.zip"
    buildspec = each.key == "executor" ? "modules/domain-apps/superplane/releases/buildspecs/executor.yml" : "modules/domain-apps/superplane/releases/buildspecs/api.yml"
  }
  environment {
    type                        = "LINUX_CONTAINER"
    image                       = "aws/codebuild/amazonlinux2-x86_64-standard:5.0"
    compute_type                = "BUILD_GENERAL1_MEDIUM"
    privileged_mode             = true
    image_pull_credentials_type = "CODEBUILD"
    environment_variable {
      name  = "ACCOUNT_ID"
      value = var.account_id
    }
    environment_variable {
      name  = "REGISTRY"
      value = "${var.account_id}.dkr.ecr.${var.region}.amazonaws.com"
    }
  }
  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.build[each.key].name
    }
  }
  tags       = local.tags
  depends_on = [aws_iam_role_policy.build]
}

output "project_names" {
  value = [for project in aws_codebuild_project.build : project.name]
}

variable "dispatcher_role_name" {
  description = "Existing reviewed GitHub build dispatcher; its trust is not managed here."
  type        = string
  validation {
    condition     = can(regex("^[A-Za-z0-9+=,.@_-]{1,64}$", var.dispatcher_role_name))
    error_message = "Select an existing dispatcher role name."
  }
}
resource "aws_iam_role_policy" "dispatcher" {
  count = var.enabled ? 1 : 0
  name  = "superplane-release-builders"
  role  = var.dispatcher_role_name
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    {
      Sid      = "DispatchReleaseBuilders", Effect = "Allow"
      Action   = ["codebuild:StartBuild", "codebuild:StopBuild", "codebuild:BatchGetBuilds", "codebuild:BatchGetProjects"]
      Resource = flatten([for name in values(local.projects) : ["arn:aws:codebuild:${var.region}:${var.account_id}:project/${name}", "arn:aws:codebuild:${var.region}:${var.account_id}:build/${name}:*"]])
    },
    {
      Sid      = "StageReleaseSource", Effect = "Allow", Action = ["s3:PutObject"]
      Resource = [for name in values(local.projects) : "arn:aws:s3:::${local.bucket}/codebuild/src/${name}/*"]
    },
    {
      Sid      = "ReadReleaseImages", Effect = "Allow"
      Action   = ["ecr:DescribeImages", "ecr:DescribeRepositories", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
      Resource = values(local.repo_arns)
    }
  ] })
}
