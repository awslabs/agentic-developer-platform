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
variable "operator_role_arn" { type = string }
variable "connection_name" {
  type = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,31}$", var.connection_name))
    error_message = "Use the existing connection name (at most 32 characters)."
  }
}
variable "node_cni_permissions" {
  type        = bool
  description = "Enable only when aws-node uses the node identity, without IRSA or Pod Identity."
}

provider "aws" {
  region              = var.region
  profile             = var.operator_profile
  allowed_account_ids = [var.account_id]
  assume_role { role_arn = var.operator_role_arn }
  default_tags {
    tags = { ManagedBy = "superplane-execution-prerequisites", Connection = var.connection_name }
  }
}

data "aws_eks_cluster" "target" { name = var.cluster_name }

locals {
  name = "adp-superplane-${var.connection_name}-node"
  documents = {
    SuperplaneNativeBootstrapV1 = "bootstrap-document.json"
    SuperplaneNodeProbeV1       = "probe-document.json"
  }
}

# Dedicated native EC2 node identity. The Product/operator role is not a node.
resource "aws_iam_role" "node" {
  name = local.name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_instance_profile" "node" {
  name = local.name
  role = aws_iam_role.node.name
}

resource "aws_iam_role_policy_attachment" "node" {
  for_each = toset([
    "AmazonEKSWorkerNodeMinimalPolicy",
    "AmazonEC2ContainerRegistryPullOnly",
    "AmazonSSMManagedInstanceCore",
  ])
  role       = aws_iam_role.node.name
  policy_arn = "arn:aws:iam::aws:policy/${each.value}"
}

resource "aws_iam_role_policy" "cluster" {
  role = aws_iam_role.node.name
  name = "SelectedCluster"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = "eks:DescribeCluster", Resource = data.aws_eks_cluster.target.arn
    }]
  })
}

resource "aws_iam_role_policy" "cni" {
  count = var.node_cni_permissions ? 1 : 0
  role  = aws_iam_role.node.name
  name  = "RegionalVpcCni"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
          "ec2:AttachNetworkInterface", "ec2:CreateNetworkInterface", "ec2:DeleteNetworkInterface",
          "ec2:DetachNetworkInterface", "ec2:ModifyNetworkInterfaceAttribute",
          "ec2:DescribeInstances", "ec2:DescribeTags", "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeInstanceTypes", "ec2:DescribeSubnets"
        ]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Effect    = "Allow", Action = "ec2:CreateTags"
        Resource  = "arn:aws:ec2:${var.region}:${var.account_id}:network-interface/*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      }
    ]
  })
}

resource "aws_eks_access_entry" "node" {
  cluster_name  = data.aws_eks_cluster.target.name
  principal_arn = aws_iam_role.node.arn
  type          = "EC2_LINUX"
  lifecycle {
    precondition {
      condition     = contains(["API", "API_AND_CONFIG_MAP"], data.aws_eks_cluster.target.access_config[0].authentication_mode)
      error_message = "The selected cluster must support EKS access entries."
    }
  }
}

# These execute only the fixed prepared-image launchers. No generic shell
# document or caller-supplied executable is installed or authorized.
resource "aws_ssm_document" "node" {
  for_each        = local.documents
  name            = each.key
  document_type   = "Command"
  document_format = "JSON"
  content         = file("${path.module}/../../../executor/node-command/${each.value}")
}

output "node_role_arn" { value = aws_iam_role.node.arn }
output "node_instance_profile_arn" { value = aws_iam_instance_profile.node.arn }
output "documents" {
  value = { for name, doc in aws_ssm_document.node : name => { arn = doc.arn, version = doc.default_version, hash = doc.hash } }
}
output "execution_ready" {
  value       = false
  description = "Prepared AMI, scoped launcher permissions, installed profile and runtime verification are separate prerequisites."
}
