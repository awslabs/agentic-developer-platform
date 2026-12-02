mock_provider "aws" {}

override_data {
  target = data.terraform_remote_state.platform
  values = {
    outputs = {
      vpc_id             = "vpc-00000000000000000"
      vpc_cidr_block     = "10.0.0.0/16"
      private_subnet_ids = ["subnet-00000000000000001", "subnet-00000000000000002"]
    }
  }
}

variables {
  environment          = "dev"
  gitlab_domain        = "gitlab.dev.adp.internal"
  route53_zone_name    = "dev.adp.internal"
  cognito_user_pool_id = "us-east-1_TestPool"
  cognito_domain       = "adp-dev"
}

run "existing_private_zone_keeps_its_owner" {
  command = plan
  assert {
    condition     = length(aws_route53_zone.private) == 0 && length(data.aws_route53_zone.private) == 1
    error_message = "Reusing an existing zone must not create or adopt it."
  }
}

run "fresh_private_zone_is_owned_by_gitlab" {
  command = plan
  variables {
    create_private_zone = true
  }
  assert {
    condition     = length(aws_route53_zone.private) == 1 && length(data.aws_route53_zone.private) == 0 && one(aws_route53_zone.private[0].vpc).vpc_id == "vpc-00000000000000000"
    error_message = "A new private zone must be scoped to the original platform VPC."
  }
}
