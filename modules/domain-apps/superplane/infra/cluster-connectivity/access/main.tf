terraform {
  required_version = ">= 1.10, < 2.0"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.73.0" }
  }
  backend "s3" {}
}

variable "region" { type = string }
variable "account_id" { type = string }
variable "cluster_name" { type = string }
variable "operator_profile" { type = string }
variable "operator_role_arn" {
  type    = string
  default = null
}
variable "principal_arn" { type = string }
variable "connection_name" { type = string }
variable "kubernetes_group" { type = string }

provider "aws" {
  region              = var.region
  profile             = var.operator_profile
  allowed_account_ids = [var.account_id]
  dynamic "assume_role" {
    for_each = var.operator_role_arn == null ? [] : [var.operator_role_arn]
    content { role_arn = assume_role.value }
  }
}

data "aws_eks_cluster" "target" { name = var.cluster_name }

# Authentication only. The maintained installer binds this group to a named
# namespace reader. No managed EKS access policy or administrator group is added.
resource "aws_eks_access_entry" "product" {
  cluster_name      = var.cluster_name
  principal_arn     = var.principal_arn
  type              = "STANDARD"
  kubernetes_groups = [var.kubernetes_group]
  tags = {
    ManagedBy  = "superplane-existing-cluster-access"
    Connection = var.connection_name
  }
  lifecycle {
    precondition {
      condition     = contains(["API", "API_AND_CONFIG_MAP"], data.aws_eks_cluster.target.access_config[0].authentication_mode)
      error_message = "The cluster owner must already enable EKS access-entry authentication."
    }
    precondition {
      condition     = startswith(var.principal_arn, "arn:aws:iam::${var.account_id}:role/") && startswith(var.kubernetes_group, "adp-superplane-registration-")
      error_message = "Use the selected target-account Product role and a dedicated registration group."
    }
  }
}

output "access_entry_arn" { value = aws_eks_access_entry.product.access_entry_arn }
