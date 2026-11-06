variable "aws_region" {
  description = "Region of the existing EKS cluster and image repository."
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
