variable "aws_account_id" {
  type        = string
  description = "Confirmed account of the build infrastructure and reviewed EKS target."
}

variable "aws_region" {
  type        = string
  description = "Explicit AWS region used by both providers and EKS token acquisition."
}

variable "environment" {
  type        = string
  description = "Reviewed tools release environment (dev or prod)."
}

variable "state_bucket" {
  type        = string
  description = "Existing private versioned bucket for reviewed source and qualified build archives. Backend settings are supplied separately."
}

variable "source_kms_key_arn" {
  type        = string
  default     = ""
  description = "Optional exact SSE-KMS key for the archive bucket; empty for SSE-S3."
}

variable "cluster_name" {
  type        = string
  description = "Reviewed existing EKS cluster; its endpoint and CA bind the Kubernetes provider."
}

variable "namespace" {
  type        = string
  description = "Dedicated adapter namespace, matching the reviewed workload renderer input."
}

variable "oidc_provider_arn" {
  type        = string
  description = "Existing IAM OIDC provider for this exact EKS cluster."
}

variable "runtime_role_name" {
  type        = string
  description = "Dedicated adapter pod role name; foundation creates trust without provider grants."
}

variable "runtime_verifier_group" {
  type        = string
  description = "Existing environment connection's EKS verifier group."
}
