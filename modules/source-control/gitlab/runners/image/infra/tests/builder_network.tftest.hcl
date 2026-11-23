mock_provider "aws" {
  mock_data "aws_vpc_security_group_rules" { defaults = { ids = [] } }
  mock_data "aws_vpc" {
    defaults = { owner_id = "123456789012", cidr_block = "10.0.0.0/16" }
  }
  mock_data "aws_prefix_list" {
    defaults = { id = "pl-00000000" }
  }
  mock_data "aws_vpc_endpoint" {
    defaults = { security_group_ids = ["sg-00000000"] }
  }
  mock_data "aws_security_group" {
    defaults = { arn = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-00000000", vpc_id = "vpc-00000000" }
  }
}

variables {
  account_id = "123456789012"
  aws_region = "us-east-1"
  builder_network = {
    vpc_id                       = "vpc-00000000"
    standalone_ingress_group_ids = ["sg-00000000"]
    interface_endpoint_ids = [
      "vpce-00000001", "vpce-00000002", "vpce-00000003", "vpce-00000004"
    ]
  }
}

override_data {
  target = data.aws_vpc_endpoint.builder["vpce-00000001"]
  values = {
    vpc_id                = "vpc-00000000"
    vpc_endpoint_type     = "Interface"
    state                 = "available"
    private_dns_enabled   = true
    service_name          = "com.amazonaws.us-east-1.ssm"
    security_group_ids    = ["sg-00000000"]
    network_interface_ids = ["eni-00000001"]
  }
}
override_data {
  target = data.aws_network_interface.builder_endpoint["eni-00000001"]
  values = {
    vpc_id     = "vpc-00000000"
    owner_id   = "123456789012"
    private_ip = "10.0.1.1"
  }
}

override_data {
  target = data.aws_vpc_endpoint.builder["vpce-00000002"]
  values = {
    vpc_id                = "vpc-00000000"
    vpc_endpoint_type     = "Interface"
    state                 = "available"
    private_dns_enabled   = true
    service_name          = "com.amazonaws.us-east-1.ssmmessages"
    security_group_ids    = ["sg-00000000"]
    network_interface_ids = ["eni-00000002"]
  }
}
override_data {
  target = data.aws_network_interface.builder_endpoint["eni-00000002"]
  values = {
    vpc_id     = "vpc-00000000"
    owner_id   = "123456789012"
    private_ip = "10.0.1.2"
  }
}

override_data {
  target = data.aws_vpc_endpoint.builder["vpce-00000003"]
  values = {
    vpc_id                = "vpc-00000000"
    vpc_endpoint_type     = "Interface"
    state                 = "available"
    private_dns_enabled   = true
    service_name          = "com.amazonaws.us-east-1.ecr.api"
    security_group_ids    = ["sg-00000000"]
    network_interface_ids = ["eni-00000003"]
  }
}
override_data {
  target = data.aws_network_interface.builder_endpoint["eni-00000003"]
  values = {
    vpc_id     = "vpc-00000000"
    owner_id   = "123456789012"
    private_ip = "10.0.1.3"
  }
}

override_data {
  target = data.aws_vpc_endpoint.builder["vpce-00000004"]
  values = {
    vpc_id                = "vpc-00000000"
    vpc_endpoint_type     = "Interface"
    state                 = "available"
    private_dns_enabled   = true
    service_name          = "com.amazonaws.us-east-1.ecr.dkr"
    security_group_ids    = ["sg-00000000"]
    network_interface_ids = ["eni-00000004"]
  }
}
override_data {
  target = data.aws_network_interface.builder_endpoint["eni-00000004"]
  values = {
    vpc_id     = "vpc-00000000"
    owner_id   = "123456789012"
    private_ip = "10.0.1.4"
  }
}

run "private_builder_reaches_only_endpoint_interfaces_and_s3" {
  command = plan
  assert {
    condition = (
      length(aws_security_group.image_builder) == 1 &&
      length(aws_security_group.image_builder[0].ingress) == 0 &&
      length(aws_security_group.image_builder[0].egress) == 2 &&
      alltrue([for rule in aws_security_group.image_builder[0].egress :
        rule.protocol == "tcp" && rule.from_port == 443 && rule.to_port == 443 &&
        length(coalesce(rule.ipv6_cidr_blocks, [])) == 0 && length(coalesce(rule.security_groups, [])) == 0
      ]) &&
      toset(flatten([for rule in aws_security_group.image_builder[0].egress : coalesce(rule.cidr_blocks, [])])) == toset([
        "10.0.1.1/32", "10.0.1.2/32", "10.0.1.3/32", "10.0.1.4/32"
      ]) &&
      toset(flatten([for rule in aws_security_group.image_builder[0].egress : coalesce(rule.prefix_list_ids, [])])) == toset(["pl-00000000"])
    )
    error_message = "The builder must reach HTTPS on exact SSM/ECR ENIs and regional S3 only, with no ingress or shared-SG destination."
  }
}

run "existing_vpc_ingress_needs_no_retained_group_rule" {
  command = plan
  variables {
    builder_network = {
      vpc_id                 = "vpc-00000000"
      interface_endpoint_ids = ["vpce-00000001", "vpce-00000002", "vpce-00000003", "vpce-00000004"]
    }
  }
  override_data {
    target = data.aws_vpc_security_group_rules.builder_endpoint["sg-00000000"]
    values = { ids = ["sgr-00000001"] }
  }
  override_data {
    target = data.aws_vpc_security_group_rule.builder_endpoint["sgr-00000001"]
    values = {
      security_group_id = "sg-00000000", security_group_rule_id = "sgr-00000001",
      is_egress         = false, ip_protocol = "tcp", from_port = 0, to_port = 65535,
      cidr_ipv4         = "10.0.0.0/16"
    }
  }
  assert {
    condition     = length(aws_vpc_security_group_ingress_rule.builder_existing_endpoint) == 0
    error_message = "Existing VPC-CIDR HTTPS coverage must not produce a redundant rule in a retained inline owner."
  }
}

run "reject_unbound_retained_group_ingress" {
  command = plan
  variables {
    builder_network = {
      vpc_id                 = "vpc-00000000"
      interface_endpoint_ids = ["vpce-00000001", "vpce-00000002", "vpce-00000003", "vpce-00000004"]
    }
  }
  expect_failures = [aws_security_group.image_builder]
}

run "reject_foreign_endpoint_group" {
  command = plan
  override_data {
    target = data.aws_security_group.builder_endpoint["sg-00000000"]
    values = { arn = "arn:aws:ec2:us-east-1:000000000000:security-group/sg-00000000", vpc_id = "vpc-00000000" }
  }
  expect_failures = [aws_security_group.image_builder]
}

run "reject_missing_registry_endpoint" {
  command = plan
  override_data {
    target = data.aws_vpc_endpoint.builder["vpce-00000004"]
    values = {
      vpc_id                = "vpc-00000000"
      vpc_endpoint_type     = "Interface"
      state                 = "available"
      private_dns_enabled   = true
      service_name          = "com.amazonaws.us-east-1.ssm"
      security_group_ids    = ["sg-00000000"]
      network_interface_ids = ["eni-00000004"]
    }
  }
  expect_failures = [aws_security_group.image_builder]
}

run "reject_unrelated_service" {
  command = plan
  override_data {
    target = data.aws_vpc_endpoint.builder["vpce-00000004"]
    values = {
      vpc_id                = "vpc-00000000"
      vpc_endpoint_type     = "Interface"
      state                 = "available"
      private_dns_enabled   = true
      service_name          = "com.amazonaws.us-east-1.secretsmanager"
      security_group_ids    = ["sg-00000000"]
      network_interface_ids = ["eni-00000004"]
    }
  }
  expect_failures = [aws_security_group.image_builder]
}

run "reject_wrong_endpoint_vpc" {
  command = plan
  override_data {
    target = data.aws_vpc_endpoint.builder["vpce-00000004"]
    values = {
      vpc_id                = "vpc-00000099"
      vpc_endpoint_type     = "Interface"
      state                 = "available"
      private_dns_enabled   = true
      service_name          = "com.amazonaws.us-east-1.ecr.dkr"
      security_group_ids    = ["sg-00000000"]
      network_interface_ids = ["eni-00000004"]
    }
  }
  expect_failures = [aws_security_group.image_builder]
}

run "reject_public_endpoint_dns" {
  command = plan
  override_data {
    target = data.aws_vpc_endpoint.builder["vpce-00000004"]
    values = {
      vpc_id                = "vpc-00000000"
      vpc_endpoint_type     = "Interface"
      state                 = "available"
      private_dns_enabled   = false
      service_name          = "com.amazonaws.us-east-1.ecr.dkr"
      security_group_ids    = ["sg-00000000"]
      network_interface_ids = ["eni-00000004"]
    }
  }
  expect_failures = [aws_security_group.image_builder]
}

run "reject_unavailable_endpoint" {
  command = plan
  override_data {
    target = data.aws_vpc_endpoint.builder["vpce-00000004"]
    values = {
      vpc_id                = "vpc-00000000"
      vpc_endpoint_type     = "Interface"
      state                 = "pending"
      private_dns_enabled   = true
      service_name          = "com.amazonaws.us-east-1.ecr.dkr"
      security_group_ids    = ["sg-00000000"]
      network_interface_ids = ["eni-00000004"]
    }
  }
  expect_failures = [aws_security_group.image_builder]
}

run "reject_foreign_endpoint_interface" {
  command = plan
  override_data {
    target = data.aws_network_interface.builder_endpoint["eni-00000004"]
    values = {
      vpc_id     = "vpc-00000000"
      owner_id   = "000000000000"
      private_ip = "10.0.1.4"
    }
  }
  expect_failures = [aws_security_group.image_builder]
}
