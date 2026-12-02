mock_provider "aws" {
  alias = "adp"
  mock_data "aws_subnet" {
    defaults = { vpc_id = "vpc-adp", map_public_ip_on_launch = false, availability_zone_id = "use1-az1" }
  }
  mock_data "aws_security_group" {
    defaults = { vpc_id = "vpc-adp" }
  }
}
mock_provider "aws" {
  alias = "target"
  mock_data "aws_subnet" {
    defaults = { vpc_id = "vpc-target", map_public_ip_on_launch = false, availability_zone_id = "use1-az1" }
  }
}
override_data {
  target = data.aws_eks_cluster.adp
  values = {
    arn        = "arn:aws:eks:us-east-1:111122223333:cluster/example-management"
    status     = "ACTIVE"
    vpc_config = [{ vpc_id = "vpc-adp", endpoint_private_access = true, cluster_security_group_id = "sg-adp" }]
  }
}
override_data {
  target = data.aws_eks_cluster.target
  values = {
    arn                   = "arn:aws:eks:us-east-1:444455556666:cluster/example-target"
    endpoint              = "https://CLUSTER.example.com"
    status                = "ACTIVE"
    vpc_config            = [{ vpc_id = "vpc-target", endpoint_private_access = true, cluster_security_group_id = "sg-target" }]
    certificate_authority = [{ data = "ZXhhbXBsZQ==" }]
  }
}
variables {
  connection_name               = "example-link"
  region                        = "us-east-1"
  adp_account_id                = "111122223333"
  target_account_id             = "444455556666"
  adp_profile                   = "example-adp"
  target_profile                = "example-target"
  adp_cluster_name              = "example-management"
  target_cluster_name           = "example-target"
  adp_subnet_ids                = ["subnet-adp"]
  target_subnet_ids             = ["subnet-target"]
  adp_source_security_group_ids = ["sg-source"]
}
run "private_api_connection" {
  command = plan
  assert {
    condition     = aws_vpclattice_resource_configuration.api.custom_domain_name == "cluster.example.com" && aws_vpclattice_resource_configuration.api.resource_configuration_definition[0].dns_resource[0].domain_name == "cluster.example.com" && output.connection.target_endpoint == "https://CLUSTER.example.com"
    error_message = "Canonicalize Lattice DNS while retaining the original EKS endpoint in registration metadata."
  }
  assert {
    condition     = aws_vpclattice_resource_gateway.this.resource_config_dns_resolution == "IN_VPC" && aws_vpclattice_resource_configuration.api.protocol == "TCP" && aws_vpclattice_resource_configuration.api.port_ranges == toset(["443"])
    error_message = "The target must resolve EKS privately and expose TCP 443 only."
  }
  assert {
    condition     = aws_vpc_endpoint.api.private_dns_enabled && aws_vpc_endpoint.api.dns_options[0].private_dns_preference == "SPECIFIED_DOMAINS_ONLY" && aws_vpc_endpoint.api.dns_options[0].private_dns_specified_domains == toset(["cluster.example.com"])
    error_message = "Preserve only the discovered EKS hostname in consumer DNS."
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.cluster_api.from_port == 443 && aws_vpc_security_group_ingress_rule.cluster_api.to_port == 443 && length(aws_ram_resource_share_accepter.adp) == 1
    error_message = "Cross-account connection must accept its share and scope target ingress."
  }
}
run "same_account_no_ram" {
  command = plan
  variables { target_account_id = "111122223333" }
  assert {
    condition     = length(aws_ram_resource_share.this) == 0 && length(aws_ram_resource_share_accepter.adp) == 0
    error_message = "Same-account connections do not need RAM sharing."
  }
}
run "organization_share_no_invitation" {
  command = plan
  variables { accept_ram_invitation = false }
  assert {
    condition     = length(aws_ram_resource_share.this) == 1 && length(aws_ram_resource_share_accepter.adp) == 0
    error_message = "Organization sharing must not wait for an invitation."
  }
}
run "private_endpoint_required" {
  command = plan
  override_data {
    target = data.aws_eks_cluster.target
    values = {
      arn                   = "arn:aws:eks:us-east-1:444455556666:cluster/example-target"
      endpoint              = "https://cluster.example.com"
      status                = "ACTIVE"
      vpc_config            = [{ vpc_id = "vpc-target", endpoint_private_access = false, cluster_security_group_id = "sg-target" }]
      certificate_authority = [{ data = "ZXhhbXBsZQ==" }]
    }
  }
  expect_failures = [terraform_data.guard]
}
