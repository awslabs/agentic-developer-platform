locals {
  insights_iam_source_refresh_enabled = var.insights_continuous_iam_admitted || var.insights_source_refresh_enabled
  insights_iam_native_refresh_enabled = var.insights_continuous_iam_admitted || var.insights_native_refresh_enabled
  insights_controller_api_id          = try(regex("^https://([a-z0-9]{10})\\.execute-api\\.${var.aws_region}\\.amazonaws\\.com/${var.environment}$", var.insights_service_gateway_url)[0], "")
  insights_controller_routes = [
    "GET/internal/v1/collection-jobs/insights-selections",
    "POST/internal/v1/collection-jobs/insights-admission",
    "POST/internal/v1/collection-jobs/insights-source-renewal",
    "GET/internal/v1/collection-jobs/*/*/insights-readback",
    "GET/internal/v1/insights/usage-export",
    "GET/agent/service/v1/insights/export",
  ]
}

resource "aws_iam_role" "service" {
  for_each             = toset(concat(["emitter", "distiller"], var.worker_image != "" ? ["worker-reader"] : []))
  name                 = "${local.prefix}-${each.key}"
  permissions_boundary = lookup(var.deployment_role_boundaries, "arn:aws:iam::${var.aws_account_id}:role/${local.prefix}-${each.key}", null)
  lifecycle {
    precondition {
      condition = toset(keys(var.deployment_role_boundaries)) == toset([
        for service in concat(["emitter", "distiller"], var.worker_image != "" ? ["worker-reader"] : []) : "arn:aws:iam::${var.aws_account_id}:role/${local.prefix}-${service}"
        ]) && can(regex("^arn:aws:iam::${var.aws_account_id}:policy/", lookup(
          var.deployment_role_boundaries, "arn:aws:iam::${var.aws_account_id}:role/${local.prefix}-${each.key}", ""
      ))) && (var.worker_image == "" || var.enable_worker_repository)
      error_message = "Admit exact same-account Insights role boundaries and explicitly enable the worker repository before deployment."
    }
  }
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = local.oidc_arn }
      Condition = { StringEquals = {
        "${local.oidc_issuer}:sub" = "system:serviceaccount:adp-insights:insights-${each.key}"
        "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
      } }
    }]
  })
}

resource "aws_iam_role_policy" "service" {
  for_each = aws_iam_role.service
  name     = "evidence-access"
  role     = each.value.id
  lifecycle {
    precondition {
      condition = !local.insights_iam_source_refresh_enabled || (
        local.insights_controller_api_id != "" &&
        (!local.insights_iam_native_refresh_enabled || var.insights_export_gateway_url == "${var.insights_service_gateway_url}/agent")
      )
      error_message = "Continuous ingestion requires the exact regional Gateway API and its delegated /agent authority."
    }
  }
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect    = "Allow"
        Action    = ["s3:ListBucket"]
        Resource  = aws_s3_bucket.evidence.arn
        Condition = { StringLike = { "s3:prefix" = each.key == "worker-reader" ? concat(["registry/v1/tenant=*/project=*/*", "pipelines/v1/*", "datasets/v2/*", "sources/v2/slots/*"], local.insights_iam_native_refresh_enabled ? ["lineage/v1/tenant=*/project=*/*"] : []) : each.key == "emitter" ? ["assurance/v1/l5/insights/contributions/*", "registry/v1/tenant=*/project=*/*"] : ["assurance/v1/*"] } }
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = aws_kms_key.evidence.arn
        Condition = { StringEquals = {
          "kms:ViaService"                   = "s3.${var.aws_region}.amazonaws.com"
          "kms:EncryptionContext:aws:s3:arn" = aws_s3_bucket.evidence.arn
        } }
      },
      {
        Effect = "Allow"
        Action = ["s3:GetObject"]
        Resource = each.key == "worker-reader" ? concat(["${aws_s3_bucket.evidence.arn}/registry/v1/tenant=*/project=*/*", "${aws_s3_bucket.evidence.arn}/pipelines/v1/*", "${aws_s3_bucket.evidence.arn}/datasets/v2/*", "${aws_s3_bucket.evidence.arn}/sources/v2/slots/*"], local.insights_iam_native_refresh_enabled ? ["${aws_s3_bucket.evidence.arn}/lineage/v1/tenant=*/project=*/*"] : []) : each.key == "emitter" ? [
          "${aws_s3_bucket.evidence.arn}/assurance/v1/l5/insights/contributions/*",
          "${aws_s3_bucket.evidence.arn}/registry/v1/tenant=*/project=*/*"
        ] : ["${aws_s3_bucket.evidence.arn}/assurance/v1/*"]
      }
      ], [for statement in [{
        Effect = "Allow"
        Action = ["s3:PutObject"]
        Resource = each.key == "worker-reader" ? concat(
          ["${aws_s3_bucket.evidence.arn}/pipelines/v1/*", "${aws_s3_bucket.evidence.arn}/datasets/v2/*", "${aws_s3_bucket.evidence.arn}/sources/v2/slots/*"],
          var.insights_admission_enabled || local.insights_iam_native_refresh_enabled ? [
            "${aws_s3_bucket.evidence.arn}/registry/v1/tenant=*/project=*/uploads/*",
            "${aws_s3_bucket.evidence.arn}/registry/v1/tenant=*/project=*/quarantine/*"
          ] : [], local.insights_iam_native_refresh_enabled ? ["${aws_s3_bucket.evidence.arn}/lineage/v1/tenant=*/project=*/*"] : []
          ) : each.key == "emitter" ? [
          "${aws_s3_bucket.evidence.arn}/assurance/v1/l5/insights/contributions/*",
          "${aws_s3_bucket.evidence.arn}/registry/v1/tenant=*/project=*/*"
        ] : ["${aws_s3_bucket.evidence.arn}/assurance/v1/*/insights/*"]
        }, {
        Effect   = "Allow"
        Action   = ["kms:GenerateDataKey"]
        Resource = aws_kms_key.evidence.arn
        Condition = { StringEquals = {
          "kms:ViaService"                   = "s3.${var.aws_region}.amazonaws.com"
          "kms:EncryptionContext:aws:s3:arn" = aws_s3_bucket.evidence.arn
        } }
        }] : statement], each.key == "worker-reader" && local.insights_iam_source_refresh_enabled ? [{
        Effect = "Allow"
        Action = ["execute-api:Invoke"]
        Resource = [for route in local.insights_controller_routes :
          "arn:aws:execute-api:${var.aws_region}:${var.aws_account_id}:${local.insights_controller_api_id}/${var.environment}/${route}"
        ]
    }] : [])
  })
}
