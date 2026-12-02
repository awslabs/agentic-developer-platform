terraform {
  required_version = ">= 1.7"
  backend "s3" {}
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
  }
}

provider "aws" {
  region              = var.aws_region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = local.tags
  }
}

variable "account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "Specify the confirmed installation account."
  }
}

variable "aws_region" {
  type    = string
  default = "us-east-1"
}

variable "environment" {
  type = string
  validation {
    condition     = contains(["dev", "test", "prod"], var.environment)
    error_message = "Select the existing deployment environment."
  }
}

variable "gitlab_alb_dns" {
  type = string
  validation {
    condition     = can(regex("^internal-[a-zA-Z0-9.-]+\\.elb\\.amazonaws\\.com$", var.gitlab_alb_dns))
    error_message = "Use the installed private GitLab ALB, not a public or arbitrary origin."
  }
}

variable "gitlab_vpc_origin_id" {
  type = string
  validation {
    condition     = can(regex("^vo_[A-Za-z0-9]+$", var.gitlab_vpc_origin_id))
    error_message = "Use the installed GitLab CloudFront VPC origin."
  }
}

variable "canonical_gitlab_url" {
  type = string
  validation {
    condition     = can(regex("^https://[A-Za-z0-9][A-Za-z0-9.-]*/gitlab$", var.canonical_gitlab_url))
    error_message = "Supply the current portal GitLab URL, including /gitlab, without credentials or a trailing slash."
  }
}

variable "web_acl_id" {
  description = "The portal's existing CloudFront web ACL, if configured."
  type        = string
  default     = ""
}

variable "logging_bucket_domain" {
  description = "The existing CloudFront logging bucket domain, if configured."
  type        = string
  default     = ""
}

locals {
  name = "adp-${var.environment}-gitlab-integrations"
  tags = {
    Project   = "adp", Environment = var.environment, Module = "gitlab",
    ManagedBy = "terraform", Purpose = "native-service-integration"
  }
  # AWS-managed policy IDs are global, documented constants. AllViewer forwards
  # Authorization, which CloudFront cannot forward as an individual header.
  caching_disabled_policy_id = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
  all_viewer_policy_id       = "216adef6-5c7f-47e4-b989-5492eafa07d3"
}

# AWS DevOps Agent's GitLab targetUrl accepts an HTTPS hostname, without a
# relative path. This endpoint serves the same GitLab through its installed
# private origin. The existing portal URL, SSO and repository identities remain
# canonical; only the machine client's request prefix is translated.
resource "aws_cloudfront_distribution" "gitlab" {
  enabled         = true
  is_ipv6_enabled = true
  comment         = local.name
  http_version    = "http2"
  price_class     = var.environment == "prod" ? "PriceClass_All" : "PriceClass_100"
  web_acl_id      = var.web_acl_id != "" ? var.web_acl_id : null

  origin {
    domain_name = var.gitlab_alb_dns
    origin_id   = "gitlab"
    origin_path = "/gitlab"
    vpc_origin_config {
      vpc_origin_id            = var.gitlab_vpc_origin_id
      origin_read_timeout      = 60
      origin_keepalive_timeout = 60
    }
  }
  default_cache_behavior {
    allowed_methods          = ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"]
    cached_methods           = ["GET", "HEAD"]
    target_origin_id         = "gitlab"
    viewer_protocol_policy   = "https-only"
    cache_policy_id          = local.caching_disabled_policy_id
    origin_request_policy_id = local.all_viewer_policy_id
    compress                 = false
  }
  viewer_certificate {
    cloudfront_default_certificate = true
  }
  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }
  dynamic "logging_config" {
    for_each = var.logging_bucket_domain == "" ? [] : [var.logging_bucket_domain]
    content {
      bucket          = logging_config.value
      prefix          = "gitlab-integrations/"
      include_cookies = false
    }
  }
  tags = { Name = local.name }
}

# This is deployment-owned identity metadata, never a user-supplied redirect.
# Consumers must also independently compare authenticated project readbacks.
resource "aws_ssm_parameter" "endpoint" {
  name = "/adp/${var.environment}/gitlab/integration-endpoint"
  type = "String"
  value = jsonencode({
    version         = 1,
    canonical_url   = var.canonical_gitlab_url,
    endpoint_url    = "https://${aws_cloudfront_distribution.gitlab.domain_name}",
    distribution_id = aws_cloudfront_distribution.gitlab.id,
    origin_id       = var.gitlab_vpc_origin_id,
    origin_path     = "/gitlab"
  })
}

output "endpoint_url" {
  value = "https://${aws_cloudfront_distribution.gitlab.domain_name}"
}

output "distribution_id" {
  value = aws_cloudfront_distribution.gitlab.id
}

output "endpoint_parameter" {
  value = aws_ssm_parameter.endpoint.name
}
