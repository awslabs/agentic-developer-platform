mock_provider "aws" {
  mock_data "aws_vpc_security_group_rules" { defaults = { ids = [] } }
  mock_data "aws_vpc" { defaults = { owner_id = "123456789012", cidr_block = "10.0.0.0/16" } }
  mock_data "aws_prefix_list" { defaults = { id = "pl-00000000" } }
  mock_data "aws_security_group" {
    defaults = { arn = "arn:aws:ec2:us-east-1:123456789012:security-group/sg-00000007", vpc_id = "vpc-00000000" }
  }
}

variables {
  account_id = "123456789012"
  aws_region = "us-east-1"
  builder_network = {
    vpc_id                       = "vpc-00000000"
    interface_endpoint_ids       = ["vpce-00000001", "vpce-00000002"]
    private_ssm_subnet_id        = "subnet-00000001"
    standalone_ingress_group_ids = ["sg-00000007"]
  }
}

override_data {
  target = data.aws_subnet.builder_ssm[0]
  values = { id = "subnet-00000001", owner_id = "123456789012", vpc_id = "vpc-00000000", map_public_ip_on_launch = false }
}
override_data {
  target = data.aws_vpc_endpoint.builder["vpce-00000001"]
  values = {
    id                    = "vpce-00000001", vpc_id = "vpc-00000000", vpc_endpoint_type = "Interface", state = "available",
    private_dns_enabled   = true, service_name = "com.amazonaws.us-east-1.ecr.api",
    network_interface_ids = ["eni-00000001"], security_group_ids = ["sg-00000007"]
  }
}
override_data {
  target = data.aws_vpc_endpoint.builder["vpce-00000002"]
  values = {
    id                    = "vpce-00000002", vpc_id = "vpc-00000000", vpc_endpoint_type = "Interface", state = "available",
    private_dns_enabled   = true, service_name = "com.amazonaws.us-east-1.ecr.dkr",
    network_interface_ids = ["eni-00000002"], security_group_ids = ["sg-00000007"]
  }
}
override_data {
  target = data.aws_network_interface.builder_endpoint["eni-00000001"]
  values = { vpc_id = "vpc-00000000", owner_id = "123456789012", private_ip = "10.0.1.1" }
}
override_data {
  target = data.aws_network_interface.builder_endpoint["eni-00000002"]
  values = { vpc_id = "vpc-00000000", owner_id = "123456789012", private_ip = "10.0.1.2" }
}
override_data {
  target = data.aws_network_interface.managed_builder_endpoint["ssm"]
  values = { vpc_id = "vpc-00000000", owner_id = "123456789012", private_ip = "10.0.2.1" }
}
override_data {
  target = data.aws_network_interface.managed_builder_endpoint["ssmmessages"]
  values = { vpc_id = "vpc-00000000", owner_id = "123456789012", private_ip = "10.0.2.2" }
}
override_resource {
  target = aws_vpc_endpoint.builder_ssm["ssm"]
  values = { network_interface_ids = ["eni-00000003"] }
}
override_resource {
  target = aws_vpc_endpoint.builder_ssm["ssmmessages"]
  values = { network_interface_ids = ["eni-00000004"] }
}
# The AWS provider refreshes the SG with the standalone rule present. Keep
# that observed ingress on subsequent plans instead of asserting an empty list.
override_resource {
  target = aws_security_group.builder_ssm[0]
  values = {
    ingress = [{
      description = "HTTPS from the isolated GitLab AMI builder", protocol = "tcp",
      from_port   = 443, to_port = 443, security_groups = ["sg-00000008"],
      cidr_blocks = [], ipv6_cidr_blocks = [], prefix_list_ids = [], self = false
    }]
  }
}

run "private_ssm_and_exact_builder_access" {
  command = apply
  assert {
    condition = length(aws_vpc_endpoint.builder_ssm) == 2 && alltrue([
      for service, endpoint in aws_vpc_endpoint.builder_ssm :
      endpoint.vpc_id == var.builder_network.vpc_id && endpoint.vpc_endpoint_type == "Interface" &&
      !endpoint.private_dns_enabled && endpoint.subnet_ids == toset(["subnet-00000001"]) &&
      jsondecode(endpoint.policy).Statement[0].Condition.ArnEquals["aws:PrincipalArn"] == "arn:aws:iam::123456789012:role/adp-dev-gitlab-runner-image-builder"
    ])
    error_message = "Only the two private SSM services and the exact temporary builder identity are allowed."
  }
  assert {
    condition = (length(aws_security_group.builder_ssm[0].egress) == 0 &&
      length(aws_vpc_security_group_ingress_rule.builder_existing_endpoint) == 1 &&
      aws_vpc_security_group_ingress_rule.builder_existing_endpoint["sg-00000007"].referenced_security_group_id == aws_security_group.image_builder[0].id &&
      aws_vpc_security_group_ingress_rule.builder_managed_ssm[0].referenced_security_group_id == aws_security_group.image_builder[0].id &&
    aws_vpc_security_group_ingress_rule.builder_managed_ssm[0].from_port == 443)
    error_message = "Endpoint access must use separate HTTPS rules from only the owned builder group."
  }
  assert {
    condition = toset(flatten([for rule in aws_security_group.image_builder[0].egress : coalesce(rule.cidr_blocks, [])])) == toset([
      "10.0.1.1/32", "10.0.1.2/32", "10.0.2.1/32", "10.0.2.2/32"
    ])
    error_message = "Builder HTTPS egress must resolve only reviewed existing and newly owned endpoint interfaces."
  }
}

run "repeat_plan_preserves_standalone_ingress_and_vpc_dns" {
  command = plan
  assert {
    condition = (
      length(aws_security_group.builder_ssm[0].ingress) == 1 &&
      one(aws_security_group.builder_ssm[0].ingress).security_groups == toset(["sg-00000008"]) &&
      alltrue([for endpoint in aws_vpc_endpoint.builder_ssm : !endpoint.private_dns_enabled])
    )
    error_message = "A second plan must retain provider-observed standalone ingress and leave VPC DNS untouched."
  }
}

run "reject_public_ssm_subnet" {
  command = plan
  override_data {
    target = data.aws_subnet.builder_ssm[0]
    values = { id = "subnet-00000001", owner_id = "123456789012", vpc_id = "vpc-00000000", map_public_ip_on_launch = true }
  }
  expect_failures = [data.aws_subnet.builder_ssm]
}

run "reject_foreign_ssm_subnet" {
  command = plan
  override_data {
    target = data.aws_subnet.builder_ssm[0]
    values = { id = "subnet-00000001", owner_id = "000000000000", vpc_id = "vpc-00000000", map_public_ip_on_launch = false }
  }
  expect_failures = [data.aws_subnet.builder_ssm]
}
