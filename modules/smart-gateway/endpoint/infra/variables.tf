variable "aws_region" {
  description = "Region of the existing EKS cluster and image repository."
  type        = string
}

variable "environment" {
  description = "Target ADP deployment environment."
  type        = string
}

variable "state_bucket" {
  description = "Existing deployment state bucket used for CodeBuild source archives."
  type        = string
}

variable "oidc_provider_arn" {
  description = "OIDC provider for the existing EKS cluster."
  type        = string
}

variable "oidc_issuer_url" {
  description = "Issuer URL for the existing EKS cluster."
  type        = string
}

variable "rds_username" {
  description = "Existing gateway database IAM username."
  type        = string
}

variable "aws_account_id" {
  description = "Allowed AWS account for the EKS cluster and image repository."
  type        = string
}

variable "cluster_name" {
  description = "Name of the existing EKS cluster."
  type        = string
}

variable "node_role_name" {
  description = "Name of the existing IAM role assigned to GPU nodes."
  type        = string
}

variable "subnet_ids" {
  description = "Existing private subnet IDs for GPU nodes."
  type        = list(string)
}

variable "security_group_ids" {
  description = "Existing node security group IDs for GPU nodes."
  type        = list(string)
}
