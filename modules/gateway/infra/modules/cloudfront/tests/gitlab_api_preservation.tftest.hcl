mock_provider "aws" {
  mock_resource "aws_cloudfront_function" {
    defaults = { arn = "arn:aws:cloudfront::123456789012:function/test-function" }
  }
}

variables {
  environment                    = "test"
  name_prefix                    = "adp-test"
  s3_bucket_regional_domain_name = "frontend.s3.us-east-1.amazonaws.com"
  s3_bucket_id                   = "frontend"
  enable_vpc_origin              = true
  internal_alb_arn               = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/gateway/abc123"
  internal_alb_dns               = "internal-gateway.us-east-1.elb.amazonaws.com"
  vpc_origin_read_timeout        = 47
  vpc_origin_keepalive_timeout   = 29
}

run "original_api_routing" {
  command = apply
}

run "materialize_gitlab_origin" {
  command = apply
  plan_options {
    target = [aws_cloudfront_vpc_origin.gitlab]
  }
  variables {
    gitlab_origin_dns = "internal-gitlab.us-east-1.elb.amazonaws.com"
    gitlab_origin_arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/gitlab/def456"
  }
}

run "add_gitlab_preserving_api_routing" {
  command = plan

  variables {
    gitlab_origin_dns = "internal-gitlab.us-east-1.elb.amazonaws.com"
    gitlab_origin_arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/gitlab/def456"
  }

  assert {
    condition     = length(aws_cloudfront_vpc_origin.api) == 1 && aws_cloudfront_vpc_origin.api[0].id == run.original_api_routing.vpc_origin_id
    error_message = "Adding GitLab must retain the original API VPC origin."
  }
  assert {
    condition = alltrue([for path in ["/api/*", "/.well-known/*"] :
      length([for route in aws_cloudfront_distribution.frontend.ordered_cache_behavior : route
      if route.path_pattern == path && route.target_origin_id == "adp-test-vpc-api-origin"]) == 1
    ])
    error_message = "API and OIDC discovery paths must continue targeting the original API origin."
  }
  assert {
    condition = length([for origin in aws_cloudfront_distribution.frontend.origin : origin if origin.origin_id == "adp-test-vpc-api-origin"]) == 1 && alltrue([for origin in aws_cloudfront_distribution.frontend.origin :
      origin.domain_name == var.internal_alb_dns && origin.vpc_origin_config[0].vpc_origin_id == run.original_api_routing.vpc_origin_id &&
      origin.vpc_origin_config[0].origin_read_timeout == 47 && origin.vpc_origin_config[0].origin_keepalive_timeout == 29
      if origin.origin_id == "adp-test-vpc-api-origin"
    ])
    error_message = "The API endpoint and nondefault connection timeouts must be retained."
  }
  assert {
    condition     = contains([for route in aws_cloudfront_distribution.frontend.ordered_cache_behavior : route.path_pattern], "/gitlab/*")
    error_message = "The existing API routes must coexist with the newly selected GitLab route."
  }
  assert {
    condition = alltrue([for origin in aws_cloudfront_distribution.frontend.origin :
      origin.vpc_origin_config[0].owner_account_id == ""
      if origin.origin_id == "adp-test-vpc-api-origin"
    ])
    error_message = "The existing same-account API origin must keep a known absent cross-account owner."
  }
  assert {
    condition = alltrue([for route in aws_cloudfront_distribution.frontend.ordered_cache_behavior :
      route.default_ttl == 0 && route.max_ttl == 0 && route.response_headers_policy_id == "" &&
      route.realtime_log_config_arn == "" && route.field_level_encryption_id == "" &&
      length(route.trusted_key_groups) == 0 && length(route.trusted_signers) == 0 &&
      route.smooth_streaming == false && route.grpc_config[0].enabled == false
      if route.path_pattern == "/.well-known/*"
    ])
    error_message = "Inserting GitLab must keep the existing well-known route defaults explicit and known."
  }
}
