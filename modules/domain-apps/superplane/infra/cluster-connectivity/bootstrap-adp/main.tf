terraform {
  required_version = ">= 1.10, < 2.0"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.73.0" }
  }
  backend "s3" {}
}
provider "aws" {
  region              = var.region
  profile             = var.adp_profile
  allowed_account_ids = [var.adp_account_id]
}
variable "region" { type = string }
variable "connection_name" { type = string }
variable "adp_account_id" { type = string }
variable "target_account_id" { type = string }
variable "adp_profile" { type = string }
variable "adp_vpc_id" { type = string }
variable "adp_subnet_ids" { type = list(string) }
variable "adp_cluster_name" { type = string }
variable "operator_principal_arn" { type = string }
locals {
  ec2    = "arn:aws:ec2:${var.region}:${var.adp_account_id}"
  target = "arn:aws:vpc-lattice:${var.region}:${var.target_account_id}"
  tags   = { ManagedBy = "superplane-cluster-connectivity", Connection = var.connection_name }
}
resource "aws_iam_role" "setup" {
  name = "superplane-connect-${var.connection_name}"
  tags = local.tags
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { AWS = var.operator_principal_arn }, Action = "sts:AssumeRole" }]
  })
  lifecycle {
    precondition {
      condition     = startswith(var.operator_principal_arn, "arn:aws:iam::${var.adp_account_id}:role/")
      error_message = "Trust only an explicitly selected existing role in the ADP account."
    }
  }
}
resource "aws_iam_role_policy" "setup" {
  role = aws_iam_role.setup.id
  name = "superplane-connection"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ReadNetwork", Effect = "Allow", Resource = "*"
        Action    = ["ec2:DescribeVpcs", "ec2:DescribeVpcAttribute", "ec2:DescribeSubnets", "ec2:DescribeSecurityGroups", "ec2:DescribeSecurityGroupRules", "ec2:DescribeVpcEndpoints", "ec2:DescribeVpcEndpointAssociations", "ec2:DescribeNetworkInterfaces", "ram:GetResourceShares", "ram:GetResourceShareInvitations", "ram:GetResourceShareAssociations", "ram:ListResources"]
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Sid      = "ReadSelectedCluster", Effect = "Allow", Action = "eks:DescribeCluster"
        Resource = "arn:aws:eks:${var.region}:${var.adp_account_id}:cluster/${var.adp_cluster_name}"
      },
      {
        Sid       = "CreateTaggedConnection", Effect = "Allow"
        Action    = ["ec2:CreateSecurityGroup", "ec2:CreateVpcEndpoint"]
        Resource  = ["${local.ec2}:security-group/*", "${local.ec2}:vpc-endpoint/*"]
        Condition = { StringEquals = { "aws:RequestTag/Connection" = var.connection_name, "aws:RequestTag/ManagedBy" = "superplane-cluster-connectivity" } }
      },
      {
        Sid      = "UseSelectedNetwork", Effect = "Allow"
        Action   = ["ec2:CreateSecurityGroup", "ec2:CreateVpcEndpoint"]
        Resource = concat(["${local.ec2}:vpc/${var.adp_vpc_id}"], [for id in var.adp_subnet_ids : "${local.ec2}:subnet/${id}"])
      },
      {
        Sid       = "ManageOwnedConnection", Effect = "Allow"
        Action    = ["ec2:CreateVpcEndpoint", "ec2:ModifyVpcEndpoint", "ec2:DeleteVpcEndpoints", "ec2:DeleteSecurityGroup", "ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress", "ec2:AuthorizeSecurityGroupEgress", "ec2:RevokeSecurityGroupEgress", "ec2:CreateTags", "ec2:DeleteTags"]
        Resource  = ["${local.ec2}:security-group/*", "${local.ec2}:vpc-endpoint/*"]
        Condition = { StringEquals = { "aws:ResourceTag/Connection" = var.connection_name, "aws:ResourceTag/ManagedBy" = "superplane-cluster-connectivity" } }
      },
      {
        Sid       = "CreateOwnedRules", Effect = "Allow", Action = "ec2:AuthorizeSecurityGroupIngress"
        Resource  = "${local.ec2}:security-group-rule/*"
        Condition = { StringEquals = { "aws:RequestTag/Connection" = var.connection_name, "aws:RequestTag/ManagedBy" = "superplane-cluster-connectivity" } }
      },
      {
        Sid       = "TagAtCreation", Effect = "Allow", Action = "ec2:CreateTags"
        Resource  = ["${local.ec2}:security-group/*", "${local.ec2}:vpc-endpoint/*", "${local.ec2}:security-group-rule/*"]
        Condition = { StringEquals = { "ec2:CreateAction" = ["CreateSecurityGroup", "CreateVpcEndpoint", "AuthorizeSecurityGroupIngress"] } }
      },
      {
        Sid      = "AcceptTargetSharing", Effect = "Allow", Action = "ram:AcceptResourceShareInvitation"
        Resource = "arn:aws:ram:${var.region}:${var.target_account_id}:resource-share-invitation/*"
      },
      {
        Sid      = "ConnectSharedResource", Effect = "Allow"
        Action   = ["vpc-lattice:GetResourceConfiguration"]
        Resource = "${local.target}:resourceconfiguration/*"
      }
    ]
  })
}
output "role_arn" { value = aws_iam_role.setup.arn }
