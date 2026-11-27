# Verify the real module's admission contract without contacting AWS.
mock_provider "aws" {}
mock_provider "kubernetes" {}
mock_provider "helm" {}
mock_provider "tls" {}
mock_provider "random" {}
mock_provider "time" {}
mock_provider "archive" {}

variables {
  environment = "test"
  cost_center = "fixture"
}

run "onboarding_default_off" {
  command = plan
  plan_options { target = [aws_ssm_parameter.product_onboarding_enabled] }
  assert {
    condition     = aws_ssm_parameter.product_onboarding_enabled.value == "false"
    error_message = "An ordinary installation must not open guided onboarding."
  }
}

run "selected_onboarding_with_profiles" {
  command = plan
  variables {
    product_profile_enabled    = true
    product_onboarding_enabled = true
  }
  plan_options { target = [aws_ssm_parameter.product_onboarding_enabled] }
  assert {
    condition     = aws_ssm_parameter.product_onboarding_enabled.value == "true" && aws_ssm_parameter.product_onboarding_enabled.name == "/adp/test/gateway/product-onboarding-enabled"
    error_message = "Selection must reach this environment's owned admission setting."
  }
}

run "profiles_required" {
  command = plan
  variables {
    product_profile_enabled    = false
    product_onboarding_enabled = true
  }
  plan_options { target = [aws_ssm_parameter.product_onboarding_enabled] }
  expect_failures = [var.product_onboarding_enabled]
}
