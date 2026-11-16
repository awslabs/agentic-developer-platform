terraform {
  required_version = ">= 1.9.0"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
  backend "s3" {}
}

variable "environment" {
  type = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,23}$", var.environment))
    error_message = "Use a deployment environment identifier."
  }
}
variable "region" {
  type = string
}
variable "repository" {
  type = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.repository))
    error_message = "Use the reviewed GitHub deployment repository."
  }
}

provider "aws" {
  region = var.region
}
data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}
data "aws_iam_openid_connect_provider" "github" {
  url = "https://token.actions.githubusercontent.com"
}
locals {
  account   = data.aws_caller_identity.current.account_id
  partition = data.aws_partition.current.partition
  prefix    = "arn:${local.partition}"
  parameter = "${local.prefix}:ssm:${var.region}:${local.account}:parameter/adp/${var.environment}"
}

# Separate from both devbox authority and the general gateway publisher. This
# identity cannot publish code, change IAM, assume another role or manage EKS.
resource "aws_iam_role" "configuration" {
  name                 = "adp-${var.environment}-gitlab-flow-trusted-deployment"
  max_session_duration = 3600
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Allow", Action = "sts:AssumeRoleWithWebIdentity",
    Principal = { Federated = data.aws_iam_openid_connect_provider.github.arn },
    Condition = { StringEquals = {
      "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com",
      "token.actions.githubusercontent.com:sub" = "repo:${var.repository}:environment:adp-gitlab-flow-deploy-${var.environment}",
    } }
  }] })
  tags = { Environment = var.environment, Component = "gitlab-delivery-flow" }
}

resource "aws_iam_role_policy" "configuration" {
  name = "gitlab-flow-configuration"
  role = aws_iam_role.configuration.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "sts:GetCallerIdentity", Resource = "*" },
    { Effect = "Allow", Action = ["lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:UpdateFunctionConfiguration"],
    Resource = "${local.prefix}:lambda:${var.region}:${local.account}:function:adp-${var.environment}-orchestration-tick" },
    { Effect = "Allow", Action = "ecr:DescribeImages", Resource = [for repo in ["adp-gateway", "adp-agent-runtime"] :
    "${local.prefix}:ecr:${var.region}:${local.account}:repository/${repo}"] },
    { Effect = "Allow", Action = "ssm:GetParameter", Resource = [
      "${local.parameter}/gateway/gitlab-flow-enabled",
      "${local.parameter}/gateway/model-root-bindings",
      "${local.parameter}/webhook-ingress/deployed-worker-image",
    ] },
    { Effect = "Allow", Action = "ssm:PutParameter", Resource = "${local.parameter}/gateway/gitlab-flow-enabled" },
  ] })
}

output "role_arn" {
  value = aws_iam_role.configuration.arn
}
