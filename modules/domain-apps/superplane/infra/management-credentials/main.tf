terraform {
  required_version = ">= 1.9"
  backend "s3" {}
  required_providers {
    aws = { source = "hashicorp/aws", version = "6.65.0" }
  }
}

variable "account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "Supply the selected management account ID."
  }
}
variable "region" { type = string }
variable "management_cluster" { type = string }
variable "namespace" {
  type = string
  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.namespace))
    error_message = "Supply the existing installation namespace."
  }
}
variable "name_prefix" {
  description = "Stable installation-specific prefix for the three new app-owned roles."
  type        = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_-]{1,45}$", var.name_prefix))
    error_message = "Use a stable IAM name prefix of at most 45 characters."
  }
}
variable "api_role_arn" {
  description = "Existing API producer role; its owner retains its lifecycle and caller permissions."
  type        = string
  validation {
    condition     = can(regex("^arn:aws:iam::${var.account_id}:role/[A-Za-z0-9+=,.@_/-]+$", var.api_role_arn))
    error_message = "Supply an exact API role in the selected management account."
  }
}
variable "actor_groups" {
  type = object({ issuer = string, projector = string })
  default = {
    issuer    = "superplane:management-issuer"
    projector = "superplane:management-projector"
  }
  validation {
    condition     = var.actor_groups.issuer != var.actor_groups.projector && alltrue([for group in values(var.actor_groups) : can(regex("^superplane:[A-Za-z0-9:_-]{1,100}$", group))])
    error_message = "Issuer and projector require distinct explicit superplane groups."
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
}
data "aws_eks_cluster" "management" { name = var.management_cluster }
data "aws_iam_role" "api" { name = reverse(split("/", var.api_role_arn))[0] }
locals {
  oidc_issuer = trimprefix(data.aws_eks_cluster.management.identity[0].oidc[0].issuer, "https://")
  tags        = { DomainApp = "superplane", Installation = var.name_prefix, ManagedBy = "terraform" }
}
data "aws_iam_openid_connect_provider" "management" {
  arn = "arn:aws:iam::${var.account_id}:oidc-provider/${local.oidc_issuer}"
}

resource "aws_iam_role" "controller" {
  name = "${var.name_prefix}-controller"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = data.aws_iam_openid_connect_provider.management.arn }
      Condition = { StringEquals = {
        "${local.oidc_issuer}:sub" = "system:serviceaccount:${var.namespace}:superplane-credential-controller"
        "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
      } }
    }]
  })
  tags = local.tags
  lifecycle {
    prevent_destroy = true
    precondition {
      condition = (
        data.aws_iam_role.api.arn == var.api_role_arn &&
        data.aws_eks_cluster.management.arn == "arn:aws:eks:${var.region}:${var.account_id}:cluster/${var.management_cluster}" &&
        data.aws_eks_cluster.management.status == "ACTIVE" &&
        contains(["API", "API_AND_CONFIG_MAP"], data.aws_eks_cluster.management.access_config[0].authentication_mode)
      )
      error_message = "Verify the existing API role and active selected management EKS cluster with access-entry authentication."
    }
  }
}
resource "aws_iam_role" "actor" {
  for_each = var.actor_groups
  name     = "${var.name_prefix}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { AWS = [aws_iam_role.controller.arn, data.aws_iam_role.api.arn] }
    }]
  })
  tags = local.tags
  lifecycle { prevent_destroy = true }
}
resource "aws_iam_role_policy" "controller" {
  name = "assume-installed-credential-actors"
  role = aws_iam_role.controller.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = "sts:AssumeRole", Resource = [for role in aws_iam_role.actor : role.arn]
    }]
  })
}
resource "aws_eks_access_entry" "actor" {
  for_each          = var.actor_groups
  cluster_name      = data.aws_eks_cluster.management.name
  principal_arn     = aws_iam_role.actor[each.key].arn
  kubernetes_groups = [each.value]
  user_name         = "${each.value}:{{SessionName}}"
  type              = "STANDARD"
  tags              = local.tags
  lifecycle { prevent_destroy = true }
}
resource "aws_iam_role_policy" "actor" {
  for_each = var.actor_groups
  name     = "verify-installed-credential-identity"
  role     = aws_iam_role.actor[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "iam:GetRole", Resource = aws_iam_role.actor[each.key].arn },
      { Effect = "Allow", Action = "eks:DescribeCluster", Resource = data.aws_eks_cluster.management.arn },
      { Effect = "Allow", Action = "eks:DescribeAccessEntry", Resource = aws_eks_access_entry.actor[each.key].access_entry_arn }
    ]
  })
}

output "controller" {
  value = { role_arn = aws_iam_role.controller.arn, role_id = aws_iam_role.controller.unique_id }
}
output "actors" {
  description = "Observed actor identities for Authority documents; issuer admission policy/binding UIDs are supplied after Kubernetes installation."
  value = { for name, role in aws_iam_role.actor : name => {
    role_arn         = role.arn
    role_id          = role.unique_id
    access_entry_arn = aws_eks_access_entry.actor[name].access_entry_arn
    username         = aws_eks_access_entry.actor[name].user_name
    group            = var.actor_groups[name]
  } }
}
output "target" {
  value = {
    account_id                 = var.account_id
    region                     = var.region
    cluster_name               = data.aws_eks_cluster.management.name
    cluster_arn                = data.aws_eks_cluster.management.arn
    endpoint                   = data.aws_eks_cluster.management.endpoint
    certificate_authority_data = data.aws_eks_cluster.management.certificate_authority[0].data
  }
}
output "management_workspace_actor_roles" {
  description = "Pass to the original control-plane root to grant the API caller AssumeRole and self GetRole."
  value       = [for role in aws_iam_role.actor : role.arn]
}
