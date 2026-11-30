# Terraform plans only; the gateway parameter does not grant a worker capability.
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

run "normal_install_materializes_control_setting" {
  command = plan
  plan_options {
    target = [aws_ssm_parameter.feature_agent_control]
  }
  assert {
    condition = (
      aws_ssm_parameter.feature_agent_control.name == "/adp/test/gateway/feature-agent-control" &&
      aws_ssm_parameter.feature_agent_control.type == "String" &&
      aws_ssm_parameter.feature_agent_control.value == "true"
    )
    error_message = "Normal gateway installation must own and enable its exact live-control parameter."
  }
}

run "explicit_opt_out_remains_off" {
  command = plan
  variables {
    feature_agent_control_enabled = false
  }
  plan_options {
    target = [aws_ssm_parameter.feature_agent_control]
  }
  assert {
    condition     = aws_ssm_parameter.feature_agent_control.value == "false"
    error_message = "A retained explicit opt-out must never become enablement."
  }
}
