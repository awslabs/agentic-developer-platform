mock_provider "aws" {
  mock_data "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/example-gateway" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/example-reconciler" }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:example-000000" }
  }
  mock_resource "aws_lb" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/gitlab/0000000000000000"
    }
  }
  mock_resource "aws_lb_target_group" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/gitlab/0000000000000000"
    }
  }
  mock_resource "aws_lb_listener" {
    defaults = {
      arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/app/gitlab/0000000000000000/0000000000000000"
    }
  }
}

override_data {
  target = data.terraform_remote_state.platform
  values = {
    outputs = {
      vpc_id             = "vpc-00000000000000000"
      vpc_cidr_block     = "10.0.0.0/16"
      private_subnet_ids = ["subnet-00000000000000001"]
    }
  }
}

variables {
  environment          = "test"
  gitlab_domain        = "gitlab.example.test"
  route53_zone_name    = "example.test"
  cognito_user_pool_id = "us-east-1_TestPool"
  cognito_domain       = "adp-test"
}

run "original_instance_birth_script" {
  command = apply
}

run "selected_bootstrap_does_not_restart_original_instance" {
  command = plan
  variables {
    cloudfront_domain = "demo.cloudfront.net"
  }
  assert {
    condition     = aws_instance.gitlab.user_data_base64 == base64gzip(run.original_instance_birth_script.bootstrap_script)
    error_message = "A selected host-bootstrap change must retain the original EC2 birth script instead of stop/starting the data-bearing instance."
  }
  assert {
    condition     = output.bootstrap_sha256 == sha256(output.bootstrap_script) && output.bootstrap_sha256 != run.original_instance_birth_script.bootstrap_sha256
    error_message = "The explicit host-convergence output must contain the current selected source and its matching hash."
  }
  assert {
    condition     = aws_instance.gitlab.user_data_replace_on_change == false && aws_instance.gitlab.root_block_device[0].delete_on_termination == false
    error_message = "The original instance and retained repository volume must keep their data protection."
  }
}

run "registry_selection_retains_host_and_uses_native_endpoint" {
  command = plan
  variables {
    cloudfront_domain          = "demo.cloudfront.net"
    container_registry_enabled = true
    container_registry_domain  = "native123.cloudfront.net"
  }
  assert {
    condition = (aws_instance.gitlab.user_data_base64 == base64gzip(run.original_instance_birth_script.bootstrap_script) &&
      strcontains(output.bootstrap_script, "registry_external_url 'https://native123.cloudfront.net'") &&
      strcontains(output.bootstrap_script, "location ^~ /gitlab/v2/") &&
      strcontains(output.bootstrap_script, "proxy_pass http://127.0.0.1:5000/v2/;") &&
    strcontains(output.bootstrap_script, "from_file '/etc/gitlab/adp-container-registry.rb'"))
    error_message = "Selecting the registry must retain the original host while rendering the owned native-endpoint configuration for explicit convergence."
  }
}
