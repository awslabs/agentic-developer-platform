# =============================================================================
# Agent Context Images Build — Variables
# =============================================================================

variable "environment" {
  description = "Environment name (dev, staging, prod)"
  type        = string
}

variable "aws_region" {
  description = "AWS region for ECR and CodeBuild"
  type        = string
}

variable "name_prefix" {
  description = "Resource naming prefix (e.g., adp-dev-agent-context)"
  type        = string
}

variable "state_bucket" {
  description = "S3 bucket holding Terraform state and CodeBuild source zips"
  type        = string
}

variable "codebuild_service_role_arns" {
  description = "Dedicated CodeBuild role ARN for each agent-context image key"
  type        = map(string)

  validation {
    condition = alltrue([
      for key in var.image_names :
      contains(keys(var.codebuild_service_role_arns), key)
    ])
    error_message = "A dedicated CodeBuild role ARN is required for every selected agent-context image."
  }
}

variable "image_names" {
  description = "Explicit image-builder subset; existing full deployments retain all five names."
  type        = set(string)
  default     = ["ingestion", "codegraph-context", "litellm-proxy", "deepwiki", "context-mcp"]
  validation {
    condition = length(var.image_names) > 0 && alltrue([
      for name in var.image_names : contains(["ingestion", "codegraph-context", "litellm-proxy", "deepwiki", "context-mcp"], name)
    ])
    error_message = "Select at least one supported agent-context image builder."
  }
}

variable "common_tags" {
  description = "Tags applied to all resources"
  type        = map(string)
  default     = {}
}
