# Operator-owned ceilings; application deployment cannot create or alter them.
# Existing role policies and attachments remain in the Insights module state.
variable "enable_insights_workload_ceilings" {
  type    = bool
  default = false
}

locals {
  insights_bucket_arn = "arn:aws:s3:::adp-${var.environment}-insights-evidence"
  insights_workload_paths = {
    emitter = {
      name  = "${var.name_prefix}-insights-emitter-registry-ceiling"
      read  = ["assurance/v1/l5/insights/contributions/*", "registry/v1/tenant=*/project=*/*"]
      write = ["assurance/v1/l5/insights/contributions/*", "registry/v1/tenant=*/project=*/*"]
    }
    worker-reader = {
      name  = "${var.name_prefix}-insights-worker-reader-ceiling"
      read  = ["registry/v1/tenant=*/project=*/*", "pipelines/v1/*", "datasets/v2/*"]
      write = ["registry/v1/tenant=*/project=*/uploads/*", "registry/v1/tenant=*/project=*/quarantine/*", "pipelines/v1/*", "datasets/v2/*"]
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
      { Effect = "Deny", NotAction = ["s3:ListBucket", "s3:GetObject", "s3:PutObject", "kms:Decrypt", "kms:GenerateDataKey"], Resource = "*" },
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
    }])
  })
}

output "insights_workload_ceilings" {
  value = { for service, policy in aws_iam_policy.insights_workload_ceiling : service => policy.arn }
}
