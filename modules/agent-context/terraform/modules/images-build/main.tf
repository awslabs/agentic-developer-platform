# =============================================================================
# Agent Context Images Build — ECR + CodeBuild
# =============================================================================
# Creates ECR repositories and CodeBuild projects for the 5 agent-context
# Docker images. Follows the per-module ownership pattern established by
# modules/domain-apps/cyber/infra/ecr.tf.
#
# A single parameterized buildspec (codebuild/bs-agent-context-image.yml) is
# shared across all 5 projects; per-project differences come from CodeBuild
# environment variables (BUILD_DIR, ECR_REPO, AWS_REGION).
# =============================================================================

locals {
  image_definitions = {
    "ingestion"         = { build_dir = "modules/agent-context/images/ingestion" }
    "codegraph-context" = { build_dir = "modules/agent-context/images/codegraph-context" }
    "litellm-proxy"     = { build_dir = "modules/agent-context/images/litellm-proxy" }
    "deepwiki"          = { build_dir = "modules/agent-context/images/deepwiki" }
    "context-mcp"       = { build_dir = "modules/agent-context/images/context-mcp" }
  }
  images = { for name, settings in local.image_definitions : name => settings if contains(var.image_names, name) }
}

# -----------------------------------------------------------------------------
# ECR Repositories
# -----------------------------------------------------------------------------

resource "aws_ecr_repository" "agent_context_images" {
  for_each             = local.images
  name                 = "${var.name_prefix}-${each.key}"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "KMS"
  }

  tags = merge(var.common_tags, {
    Component = "agent-context-images"
    Image     = each.key
  })
}

# -----------------------------------------------------------------------------
# ECR Lifecycle Policies
# DeepWiki and ingestion store digest-pinned build inputs: preserve tagged
# manifests so runtime publications cannot expire required curl/indexer donors.
# Other repositories retain their existing last-10 policy.
# -----------------------------------------------------------------------------

resource "aws_ecr_lifecycle_policy" "agent_context_images" {
  for_each   = aws_ecr_repository.agent_context_images
  repository = each.value.name

  policy = jsonencode({
    rules = concat([
      {
        rulePriority = 1
        description  = "Expire untagged images older than 7 days"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 7
        }
        action = { type = "expire" }
      }
      ], contains(["deepwiki", "ingestion"], each.key) ? [] : [
      {
        rulePriority = 2
        description  = "Keep last 10 tagged images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 10
        }
        action = { type = "expire" }
      }
    ])
  })
}

# -----------------------------------------------------------------------------
# CodeBuild Projects (one per image, single shared buildspec)
# -----------------------------------------------------------------------------

resource "aws_codebuild_project" "agent_context_images" {
  for_each     = local.images
  name         = "${var.name_prefix}-${each.key}-build"
  description  = "Build + push agent-context/${each.key} image to ECR on Dockerfile change"
  service_role = var.codebuild_service_role_arns[each.key]

  artifacts {
    type = "NO_ARTIFACTS"
  }

  source {
    type      = "S3"
    location  = "${var.state_bucket}/codebuild/src/${var.name_prefix}-${each.key}-build/explicit-source-required.zip"
    buildspec = "codebuild/bs-agent-context-image.yml"
  }

  environment {
    type                        = "LINUX_CONTAINER"
    image                       = "aws/codebuild/amazonlinux2-x86_64-standard:5.0"
    compute_type                = "BUILD_GENERAL1_MEDIUM"
    privileged_mode             = true
    image_pull_credentials_type = "CODEBUILD"

    environment_variable {
      name  = "BUILD_DIR"
      type  = "PLAINTEXT"
      value = each.value.build_dir
    }

    environment_variable {
      name  = "ECR_REPO"
      type  = "PLAINTEXT"
      value = aws_ecr_repository.agent_context_images[each.key].repository_url
    }

    environment_variable {
      name  = "AWS_REGION"
      type  = "PLAINTEXT"
      value = var.aws_region
    }
  }

  build_timeout = 60

  logs_config {
    cloudwatch_logs {
      status      = "ENABLED"
      group_name  = "/aws/codebuild/${var.name_prefix}-${each.key}-build"
      stream_name = ""
    }
  }

  tags = merge(var.common_tags, {
    Component = "agent-context-images"
    Image     = each.key
  })
}
