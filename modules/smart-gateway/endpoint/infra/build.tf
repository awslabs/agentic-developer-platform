locals {
  image_build_name = "adp-${var.environment}-smart-endpoint-image-build"
}

data "aws_iam_policy_document" "reconciler_assume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [var.oidc_provider_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${trimprefix(var.oidc_issuer_url, "https://")}:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "${trimprefix(var.oidc_issuer_url, "https://")}:sub"
      values   = ["system:serviceaccount:adp-gateway:smart-endpoint-reconciler"]
    }
  }
}

resource "aws_iam_role" "reconciler" {
  name                 = "adp-${var.environment}-smart-endpoint-reconciler"
  assume_role_policy   = data.aws_iam_policy_document.reconciler_assume.json
  permissions_boundary = "arn:aws:iam::${var.aws_account_id}:policy/adp-${var.environment}-smart-endpoint-reconciler-ceiling"
}

resource "aws_iam_role_policy" "reconciler_database" {
  name = "database-connection"
  role = aws_iam_role.reconciler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["rds-db:connect"]
      Resource = "arn:aws:rds-db:${var.aws_region}:${var.aws_account_id}:dbuser:*/${var.rds_username}"
    }]
  })
}

output "reconciler_role_arn" {
  value = aws_iam_role.reconciler.arn
}

data "aws_iam_policy_document" "image_build_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["codebuild.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = ["arn:aws:codebuild:${var.aws_region}:${var.aws_account_id}:project/${local.image_build_name}"]
    }
  }
}

resource "aws_iam_role" "image_build" {
  name                 = local.image_build_name
  assume_role_policy   = data.aws_iam_policy_document.image_build_assume.json
  permissions_boundary = "arn:aws:iam::${var.aws_account_id}:policy/adp-${var.environment}-smart-endpoint-image_build-ceiling"
}

data "aws_iam_policy_document" "image_build" {
  statement {
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["arn:aws:s3:::${var.state_bucket}/codebuild/src/${local.image_build_name}/*"]
  }
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.image_build.arn}:*"]
  }
  statement {
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    actions = [
      "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload",
      "ecr:DescribeImages", "ecr:GetDownloadUrlForLayer", "ecr:InitiateLayerUpload",
      "ecr:PutImage", "ecr:UploadLayerPart"
    ]
    resources = [aws_ecr_repository.von.arn, aws_ecr_repository.reconciler.arn]
  }
}

resource "aws_iam_role_policy" "image_build" {
  name   = "image-publish"
  role   = aws_iam_role.image_build.id
  policy = data.aws_iam_policy_document.image_build.json
}

resource "aws_cloudwatch_log_group" "image_build" {
  name              = "/aws/codebuild/${local.image_build_name}"
  retention_in_days = 14
}

resource "aws_codebuild_project" "image_build" {
  name           = local.image_build_name
  service_role   = aws_iam_role.image_build.arn
  build_timeout  = 120
  queued_timeout = 60

  source {
    type      = "S3"
    location  = "${var.state_bucket}/codebuild/src/${local.image_build_name}/bootstrap.zip"
    buildspec = "codebuild/bs-smart-endpoint-build.yml"
  }

  artifacts {
    type = "NO_ARTIFACTS"
  }

  environment {
    compute_type                = "BUILD_GENERAL1_LARGE"
    image                       = "aws/codebuild/standard:7.0"
    type                        = "LINUX_CONTAINER"
    privileged_mode             = true
    image_pull_credentials_type = "CODEBUILD"
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.image_build.name
    }
  }
}
