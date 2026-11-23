# Optional preparation for the private Packer builder. Job hosts use their own
# runner-stack security groups and never receive this profile or network group.
variable "builder_network" {
  description = "Reviewed EKS VPC and existing endpoint IDs. Set private_ssm_subnet_id to create module-owned SSM/SSMMessages endpoints when absent. Null preserves identity-only installations."
  type = object({
    vpc_id                       = string
    interface_endpoint_ids       = set(string)
    private_ssm_subnet_id        = optional(string)
    standalone_ingress_group_ids = optional(set(string), [])
  })
  default = null
  validation {
    condition = var.builder_network == null ? true : (
      can(regex("^vpc-[0-9a-f]{8,17}$", var.builder_network.vpc_id)) &&
      length(var.builder_network.interface_endpoint_ids) >= (var.builder_network.private_ssm_subnet_id == null ? 4 : 2) &&
      alltrue([for id in var.builder_network.interface_endpoint_ids : can(regex("^vpce-[0-9a-f]{8,17}$", id))]) &&
      alltrue([for id in var.builder_network.standalone_ingress_group_ids : can(regex("^sg-[0-9a-f]{8,17}$", id))]) &&
      (var.builder_network.private_ssm_subnet_id == null || can(regex("^subnet-[0-9a-f]{8,17}$", var.builder_network.private_ssm_subnet_id)))
    )
    error_message = "Supply the exact VPC and existing endpoints. Existing ECR API/DKR are required; use an exact private subnet only when this module must create absent SSM/SSMMessages endpoints."
  }
}

data "aws_vpc" "builder" {
  count = var.builder_network == null ? 0 : 1
  id    = var.builder_network.vpc_id
}

data "aws_vpc_endpoint" "builder" {
  for_each = var.builder_network == null ? toset([]) : var.builder_network.interface_endpoint_ids
  id       = each.key
}

locals {
  builder_managed_ssm_services = try(var.builder_network.private_ssm_subnet_id, null) == null ? toset([]) : toset(["ssm", "ssmmessages"])
  builder_required_services    = toset([for name in(length(local.builder_managed_ssm_services) == 0 ? ["ssm", "ssmmessages", "ecr.api", "ecr.dkr"] : ["ecr.api", "ecr.dkr"]) : "com.amazonaws.${var.aws_region}.${name}"])
  builder_allowed_services     = toset([for name in ["ssm", "ssmmessages", "ec2messages", "ecr.api", "ecr.dkr"] : "com.amazonaws.${var.aws_region}.${name}"])
  builder_eni_ids              = toset(flatten([for endpoint in data.aws_vpc_endpoint.builder : endpoint.network_interface_ids]))
  builder_existing_endpoint_security_groups = toset(flatten([
    for endpoint in data.aws_vpc_endpoint.builder : endpoint.security_group_ids
  ]))
  # The platform's ECR endpoints may already use the EKS group's source-owned
  # VPC-CIDR rule. Do not add redundant standalone ingress to an inline owner.
  builder_covered_endpoint_security_groups = toset([
    for id in local.builder_existing_endpoint_security_groups : id if anytrue([
      for rule in data.aws_vpc_security_group_rule.builder_endpoint :
      rule.security_group_id == id && !rule.is_egress &&
      (rule.ip_protocol == "-1" || (rule.ip_protocol == "tcp" && try(rule.from_port <= 443 && rule.to_port >= 443, false))) &&
      rule.cidr_ipv4 == data.aws_vpc.builder[0].cidr_block
    ])
  ])
  builder_endpoint_groups_needing_ingress = setsubtract(
    local.builder_existing_endpoint_security_groups, local.builder_covered_endpoint_security_groups
  )
}

data "aws_security_group" "builder_endpoint" {
  for_each = local.builder_existing_endpoint_security_groups
  id       = each.key
}

data "aws_vpc_security_group_rules" "builder_endpoint" {
  for_each = local.builder_existing_endpoint_security_groups
  filter {
    name   = "group-id"
    values = [each.key]
  }
}

data "aws_vpc_security_group_rule" "builder_endpoint" {
  for_each               = toset(flatten([for group in data.aws_vpc_security_group_rules.builder_endpoint : group.ids]))
  security_group_rule_id = each.key
}

data "aws_network_interface" "builder_endpoint" {
  for_each = local.builder_eni_ids
  id       = each.key
}

data "aws_prefix_list" "builder_s3" {
  count = var.builder_network == null ? 0 : 1
  name  = "com.amazonaws.${var.aws_region}.s3"
}

resource "aws_security_group" "image_builder" {
  count       = var.builder_network == null ? 0 : 1
  name        = local.name
  description = "Private GitLab AMI builder: SSM, ECR and regional S3 HTTPS only"
  vpc_id      = var.builder_network.vpc_id
  ingress     = []
  egress {
    description = "Exact private SSM and ECR endpoint interfaces"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = sort(concat(
      [for eni in data.aws_network_interface.builder_endpoint : "${eni.private_ip}/32"],
      [for eni in data.aws_network_interface.managed_builder_endpoint : "${eni.private_ip}/32"]
    ))
  }
  egress {
    description     = "Regional S3 packages and ECR image layers"
    from_port       = 443
    to_port         = 443
    protocol        = "tcp"
    prefix_list_ids = [data.aws_prefix_list.builder_s3[0].id]
  }
  tags = local.tags

  lifecycle {
    precondition {
      condition = alltrue([
        for id, group in data.aws_security_group.builder_endpoint :
        group.arn == "arn:aws:ec2:${var.aws_region}:${var.account_id}:security-group/${id}" && group.vpc_id == var.builder_network.vpc_id
        ]) && length(setsubtract(local.builder_endpoint_groups_needing_ingress,
        var.builder_network.standalone_ingress_group_ids)) == 0 && length(setsubtract(
      var.builder_network.standalone_ingress_group_ids, local.builder_existing_endpoint_security_groups)) == 0
      error_message = "Existing endpoint ingress must already cover this VPC or have an explicit standalone-ingress owner binding. Never add rules to an authoritative inline owner."
    }
    precondition {
      condition = (
        data.aws_vpc.builder[0].owner_id == var.account_id &&
        alltrue([for endpoint in data.aws_vpc_endpoint.builder :
          endpoint.vpc_id == var.builder_network.vpc_id && endpoint.vpc_endpoint_type == "Interface" &&
          endpoint.state == "available" && endpoint.private_dns_enabled &&
          contains(local.builder_allowed_services, endpoint.service_name)
        ]) &&
        length(setsubtract(local.builder_required_services, toset([for endpoint in data.aws_vpc_endpoint.builder : endpoint.service_name]))) == 0 &&
        (length(local.builder_managed_ssm_services) == 0 || alltrue([
          for endpoint in data.aws_vpc_endpoint.builder : !contains(["com.amazonaws.${var.aws_region}.ssm", "com.amazonaws.${var.aws_region}.ssmmessages"], endpoint.service_name)
        ]))
      )
      error_message = "Builder endpoints must be available private SSM/ECR interfaces in the reviewed account, VPC and region."
    }
    precondition {
      condition = length(local.builder_eni_ids) >= (length(local.builder_managed_ssm_services) == 0 ? 4 : 2) && alltrue([for eni in data.aws_network_interface.builder_endpoint :
        eni.vpc_id == var.builder_network.vpc_id && eni.owner_id == var.account_id
        ]) && alltrue([for eni in data.aws_network_interface.managed_builder_endpoint :
        eni.vpc_id == var.builder_network.vpc_id && eni.owner_id == var.account_id
      ])
      error_message = "Resolve owned endpoint interfaces before granting builder egress."
    }
  }
}

# These separate rules preserve ownership of existing endpoint groups; the
# shared groups themselves, their other rules and their endpoints are retained.
resource "aws_vpc_security_group_ingress_rule" "builder_existing_endpoint" {
  for_each                     = local.builder_endpoint_groups_needing_ingress
  security_group_id            = each.value
  referenced_security_group_id = aws_security_group.image_builder[0].id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  description                  = "HTTPS from the isolated GitLab AMI builder"
  tags                         = local.tags
}

output "builder_security_group_id" {
  value = try(aws_security_group.image_builder[0].id, null)
}
