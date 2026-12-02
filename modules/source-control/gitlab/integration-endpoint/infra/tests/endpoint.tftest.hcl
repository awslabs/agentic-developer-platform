mock_provider "aws" {}

variables {
  account_id           = "123456789012"
  environment          = "test"
  gitlab_alb_dns       = "internal-adp-test-gitlab-alb-123.us-east-1.elb.amazonaws.com"
  gitlab_vpc_origin_id = "vo_existingGitlab"
  canonical_gitlab_url = "https://portal.example.com/gitlab"
}

run "preserve_installed_private_origin" {
  command = plan
  assert {
    condition = (
      length(aws_cloudfront_distribution.gitlab.origin) == 1 &&
      tolist(aws_cloudfront_distribution.gitlab.origin)[0].origin_path == "/gitlab" &&
      tolist(aws_cloudfront_distribution.gitlab.origin)[0].vpc_origin_config[0].vpc_origin_id == "vo_existingGitlab"
    )
    error_message = "The root endpoint must translate to the installed private GitLab origin."
  }
  assert {
    condition = (
      aws_cloudfront_distribution.gitlab.default_cache_behavior[0].cache_policy_id == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad" &&
      aws_cloudfront_distribution.gitlab.default_cache_behavior[0].origin_request_policy_id == "216adef6-5c7f-47e4-b989-5492eafa07d3" &&
      aws_cloudfront_distribution.gitlab.default_cache_behavior[0].viewer_protocol_policy == "https-only"
    )
    error_message = "Authenticated source requests must use HTTPS, retain authorization, and never be cached."
  }
}

run "reject_arbitrary_origin" {
  command = plan
  variables {
    gitlab_alb_dns = "external.example.com"
  }
  expect_failures = [var.gitlab_alb_dns]
}

run "reject_credential_url" {
  command = plan
  variables {
    canonical_gitlab_url = "https://credential@portal.example.com/gitlab"
  }
  expect_failures = [var.canonical_gitlab_url]
}
