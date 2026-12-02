# Operator-owned ceilings; application deployment cannot create or alter them.
# Existing role policies and attachments remain in the Insights module state.
variable "enable_insights_workload_ceilings" {
  type    = bool
  default = false
}

variable "insights_continuous_gateway_api_id" {
  type        = string
  default     = ""
  description = "Reviewed same-account REST API ID; empty leaves continuous service access disabled."
  validation {
    condition     = var.insights_continuous_gateway_api_id == "" || can(regex("^[a-z0-9]{10}$", var.insights_continuous_gateway_api_id))
    error_message = "Select an exact REST API ID; wildcards and paths are forbidden."
  }
}

locals {
  insights_continuous_paths = var.insights_continuous_gateway_api_id == "" ? [] : ["sources/v2/slots/*", "lineage/v1/tenant=*/project=*/*"]
  insights_controller_routes = [
    "GET/internal/v1/collection-jobs/insights-selections",
    "POST/internal/v1/collection-jobs/insights-admission",
    "POST/internal/v1/collection-jobs/insights-source-renewal",
    "GET/internal/v1/collection-jobs/*/*/insights-readback",
    "GET/internal/v1/insights/usage-export",
    "GET/agent/service/v1/insights/export",
  ]
  insights_controller_api_resources = [for route in local.insights_controller_routes :
    "arn:aws:execute-api:${var.aws_region}:${data.aws_caller_identity.current.account_id}:${var.insights_continuous_gateway_api_id}/${var.environment}/${route}"
  ]

  insights_bucket_arn = "arn:aws:s3:::adp-${var.environment}-insights-evidence"
  insights_workload_paths = {
    emitter = {
      name  = "${var.name_prefix}-insights-emitter-registry-ceiling"
      read  = ["assurance/v1/l5/insights/contributions/*", "registry/v1/tenant=*/project=*/*"]
      write = ["assurance/v1/l5/insights/contributions/*", "registry/v1/tenant=*/project=*/*"]
    }
    worker-reader = {
      name  = "${var.name_prefix}-insights-worker-reader-ceiling"
      read  = concat(["registry/v1/tenant=*/project=*/*", "pipelines/v1/*", "datasets/v2/*"], local.insights_continuous_paths)
      write = concat(["registry/v1/tenant=*/project=*/uploads/*", "registry/v1/tenant=*/project=*/quarantine/*", "pipelines/v1/*", "datasets/v2/*"], local.insights_continuous_paths)
    }
  }
  insights_kms_context = {
    "kms:ViaService"                   = "s3.${var.aws_region}.amazonaws.com"
    "kms:CallerAccount"                = data.aws_caller_identity.current.account_id
    "kms:EncryptionContext:aws:s3:arn" = local.insights_bucket_arn
  }
}

resource "aws_iam_policy" "insights_workload_ceiling" {
  for_each = var.enable_insights_workload_ceilings ? local.insights_workload_paths : {}
  name     = each.value.name
  lifecycle {
    precondition {
      condition     = startswith(var.insights_evidence_kms_key_arn, "arn:aws:kms:${var.aws_region}:${data.aws_caller_identity.current.account_id}:key/")
      error_message = "Insights ceilings require the verified existing evidence key in this account and region."
    }
  }
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect    = "Allow", Action = ["s3:ListBucket"], Resource = local.insights_bucket_arn,
        Condition = { StringLike = { "s3:prefix" = each.value.read } }
      },
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = [for path in each.value.read : "${local.insights_bucket_arn}/${path}"] },
      { Effect = "Allow", Action = ["s3:PutObject"], Resource = [for path in each.value.write : "${local.insights_bucket_arn}/${path}"] },
      {
        Effect    = "Allow", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = var.insights_evidence_kms_key_arn,
        Condition = { StringEquals = local.insights_kms_context }
      },
      { Effect = "Deny", NotAction = concat(["s3:ListBucket", "s3:GetObject", "s3:PutObject", "kms:Decrypt", "kms:GenerateDataKey"], each.key == "worker-reader" && var.insights_continuous_gateway_api_id != "" ? ["execute-api:Invoke"] : []), Resource = "*" },
      { Effect = "Deny", Action = ["s3:ListBucket"], NotResource = local.insights_bucket_arn },
      {
        Effect    = "Deny", Action = ["s3:ListBucket"], Resource = local.insights_bucket_arn,
        Condition = { StringNotLikeIfExists = { "s3:prefix" = each.value.read } }
      },
      { Effect = "Deny", Action = ["s3:GetObject"], NotResource = [for path in each.value.read : "${local.insights_bucket_arn}/${path}"] },
      { Effect = "Deny", Action = ["s3:PutObject"], NotResource = [for path in each.value.write : "${local.insights_bucket_arn}/${path}"] },
      { Effect = "Deny", Action = ["kms:Decrypt", "kms:GenerateDataKey"], NotResource = var.insights_evidence_kms_key_arn }
      ], [for key, value in local.insights_kms_context : {
        Effect    = "Deny", Action = ["kms:Decrypt", "kms:GenerateDataKey"], Resource = "*",
        Condition = { StringNotEqualsIfExists = { (key) = value } }
        }], [for statement in [
        { Effect = "Allow", Action = ["execute-api:Invoke"], Resource = local.insights_controller_api_resources },
        { Effect = "Deny", Action = ["execute-api:Invoke"], NotResource = local.insights_controller_api_resources },
    ] : statement if each.key == "worker-reader" && var.insights_continuous_gateway_api_id != ""])
  })
}

output "insights_workload_ceilings" {
  value = { for service, policy in aws_iam_policy.insights_workload_ceiling : service => policy.arn }
}
