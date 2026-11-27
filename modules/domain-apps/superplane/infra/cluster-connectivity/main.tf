terraform {
  required_version = ">= 1.10, < 2.0"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.73.0" }
  }
  backend "s3" {}
}

provider "aws" {
  alias               = "adp"
  region              = var.region
  profile             = var.adp_profile
  allowed_account_ids = [var.adp_account_id]
  dynamic "assume_role" {
    for_each = var.adp_role_arn == null ? [] : [var.adp_role_arn]
    content { role_arn = assume_role.value }
  }
  default_tags { tags = local.tags }
}

provider "aws" {
  alias               = "target"
  region              = var.region
  profile             = var.target_profile
  shared_config_files = var.target_config_file == null ? null : [var.target_config_file]
  allowed_account_ids = [var.target_account_id]
  default_tags { tags = local.tags }
}

locals {
  tags          = { ManagedBy = "superplane-cluster-connectivity", Connection = var.connection_name }
  cross_account = var.adp_account_id != var.target_account_id
  # EKS can return uppercase labels; Lattice canonicalizes DNS names to lowercase.
  hostname   = lower(trimprefix(data.aws_eks_cluster.target.endpoint, "https://"))
  adp_vpc    = data.aws_eks_cluster.adp.vpc_config[0].vpc_id
  target_vpc = data.aws_eks_cluster.target.vpc_config[0].vpc_id
  cluster_sg = data.aws_eks_cluster.target.vpc_config[0].cluster_security_group_id
}

data "aws_eks_cluster" "adp" {
  provider = aws.adp
  name     = var.adp_cluster_name
}
data "aws_eks_cluster" "target" {
  provider = aws.target
  name     = var.target_cluster_name
}
data "aws_subnet" "adp" {
  provider = aws.adp
  for_each = toset(var.adp_subnet_ids)
  id       = each.value
}
data "aws_subnet" "target" {
  provider = aws.target
  for_each = toset(var.target_subnet_ids)
  id       = each.value
}
data "aws_security_group" "source" {
  provider = aws.adp
  for_each = toset(var.adp_source_security_group_ids)
  id       = each.value
}

resource "terraform_data" "guard" {
  input = [data.aws_eks_cluster.adp.arn, data.aws_eks_cluster.target.arn]
  lifecycle {
    precondition {
      condition     = data.aws_eks_cluster.adp.status == "ACTIVE" && data.aws_eks_cluster.target.status == "ACTIVE"
      error_message = "Both existing clusters must be ACTIVE."
    }
    precondition {
      condition     = data.aws_eks_cluster.target.vpc_config[0].endpoint_private_access
      error_message = "Enable the target's private Kubernetes endpoint through its owner before connecting."
    }
    precondition {
      condition     = local.adp_vpc != local.target_vpc || local.cross_account
      error_message = "The clusters already share a VPC; use existing private connectivity."
    }
    precondition {
      condition     = alltrue([for s in data.aws_subnet.adp : s.vpc_id == local.adp_vpc && !s.map_public_ip_on_launch]) && alltrue([for s in data.aws_subnet.target : s.vpc_id == local.target_vpc && !s.map_public_ip_on_launch])
      error_message = "Select private subnets belonging to each cluster's VPC."
    }
    precondition {
      condition     = length(distinct([for s in data.aws_subnet.adp : s.availability_zone_id])) == length(var.adp_subnet_ids) && length(distinct([for s in data.aws_subnet.target : s.availability_zone_id])) == length(var.target_subnet_ids)
      error_message = "Select at most one subnet per Availability Zone on each side."
    }
    precondition {
      condition     = alltrue([for s in data.aws_security_group.source : s.vpc_id == local.adp_vpc])
      error_message = "Source security groups must identify the actual ADP callers in the ADP VPC."
    }
  }
}

resource "aws_security_group" "gateway" {
  provider    = aws.target
  name_prefix = "${var.connection_name}-rgw-"
  description = "Superplane resource gateway: outbound Kubernetes API only"
  vpc_id      = local.target_vpc
  depends_on  = [terraform_data.guard]
}
resource "aws_vpc_security_group_egress_rule" "gateway_api" {
  provider                     = aws.target
  security_group_id            = aws_security_group.gateway.id
  referenced_security_group_id = local.cluster_sg
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
}
resource "aws_vpc_security_group_ingress_rule" "cluster_api" {
  provider                     = aws.target
  security_group_id            = local.cluster_sg
  referenced_security_group_id = aws_security_group.gateway.id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  description                  = "Superplane connection ${var.connection_name}"
}
resource "aws_vpclattice_resource_gateway" "this" {
  provider                       = aws.target
  name                           = var.connection_name
  vpc_id                         = local.target_vpc
  subnet_ids                     = var.target_subnet_ids
  security_group_ids             = [aws_security_group.gateway.id]
  ip_address_type                = "IPV4"
  resource_config_dns_resolution = "IN_VPC"
  depends_on                     = [aws_vpc_security_group_egress_rule.gateway_api, aws_vpc_security_group_ingress_rule.cluster_api]
}
resource "aws_vpclattice_resource_configuration" "api" {
  provider                    = aws.target
  name                        = var.connection_name
  type                        = "SINGLE"
  protocol                    = "TCP"
  port_ranges                 = ["443"]
  resource_gateway_identifier = aws_vpclattice_resource_gateway.this.id
  # Preserve the EKS hostname for TLS and registration's immutable target.
  # EKS owns the domain; the consumer explicitly opts into this exact domain.
  custom_domain_name                             = local.hostname
  allow_association_to_shareable_service_network = false
  resource_configuration_definition {
    dns_resource {
      domain_name     = local.hostname
      ip_address_type = "IPV4"
    }
  }
}
resource "aws_ram_resource_share" "this" {
  provider                  = aws.target
  count                     = local.cross_account ? 1 : 0
  name                      = var.connection_name
  allow_external_principals = var.accept_ram_invitation
}
resource "aws_ram_resource_association" "this" {
  provider           = aws.target
  count              = local.cross_account ? 1 : 0
  resource_arn       = aws_vpclattice_resource_configuration.api.arn
  resource_share_arn = aws_ram_resource_share.this[0].arn
}
resource "aws_ram_principal_association" "adp" {
  provider           = aws.target
  count              = local.cross_account ? 1 : 0
  principal          = var.adp_account_id
  resource_share_arn = aws_ram_resource_share.this[0].arn
  depends_on         = [aws_ram_resource_association.this]
}
resource "aws_ram_resource_share_accepter" "adp" {
  provider   = aws.adp
  count      = local.cross_account && var.accept_ram_invitation ? 1 : 0
  share_arn  = aws_ram_resource_share.this[0].arn
  depends_on = [aws_ram_principal_association.adp]
}
resource "aws_security_group" "endpoint" {
  provider    = aws.adp
  name_prefix = "${var.connection_name}-endpoint-"
  description = "Superplane Kubernetes API endpoint"
  vpc_id      = local.adp_vpc
  depends_on  = [terraform_data.guard]
}
resource "aws_vpc_security_group_ingress_rule" "endpoint" {
  provider                     = aws.adp
  for_each                     = toset(var.adp_source_security_group_ids)
  security_group_id            = aws_security_group.endpoint.id
  referenced_security_group_id = each.value
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
}
resource "aws_vpc_endpoint" "api" {
  provider                   = aws.adp
  vpc_id                     = local.adp_vpc
  vpc_endpoint_type          = "Resource"
  resource_configuration_arn = aws_vpclattice_resource_configuration.api.arn
  subnet_ids                 = var.adp_subnet_ids
  security_group_ids         = [aws_security_group.endpoint.id]
  ip_address_type            = "ipv4"
  private_dns_enabled        = true
  dns_options {
    # Resource endpoints reject DnsRecordIpType; ip_address_type is set above.
    private_dns_preference        = "SPECIFIED_DOMAINS_ONLY"
    private_dns_specified_domains = [local.hostname]
  }
  depends_on = [aws_ram_principal_association.adp, aws_ram_resource_share_accepter.adp, aws_vpc_security_group_ingress_rule.endpoint]
}

output "connection" {
  value = {
    adp_cluster_arn            = data.aws_eks_cluster.adp.arn
    target_cluster_arn         = data.aws_eks_cluster.target.arn
    endpoint_id                = aws_vpc_endpoint.api.id
    endpoint_eni_ids           = aws_vpc_endpoint.api.network_interface_ids
    resource_gateway_id        = aws_vpclattice_resource_gateway.this.id
    resource_configuration_arn = aws_vpclattice_resource_configuration.api.arn
    target_endpoint            = data.aws_eks_cluster.target.endpoint
    target_ca                  = data.aws_eks_cluster.target.certificate_authority[0].data
    region                     = var.region
    # This is configuration, never an assertion that a pod reached the endpoint.
    verification_required = true
  }
}
