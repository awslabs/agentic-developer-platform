variable "account_id" { type = string }
variable "environment" { type = string }
variable "aws_region" { type = string }
variable "cluster_name" { type = string }
variable "cluster_endpoint" { type = string }
variable "cluster_ca" { type = string }
variable "oidc_issuer" { type = string }
variable "oidc_provider_arn" { type = string }
variable "rds_host" { type = string }
variable "rds_resource_id" { type = string }
variable "rds_master_secret_arn" { type = string }
variable "verification_keys" { type = string }
variable "image" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com/[a-z0-9/_-]+@sha256:[0-9a-f]{64}$", var.image))
    error_message = "The selected Door image must be an immutable ECR digest."
  }
}
