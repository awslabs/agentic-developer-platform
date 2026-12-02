# Only absent private SSM services are added. The native driver checks current
# VPC ownership before creation; it never adopts an existing endpoint.
data "aws_subnet" "builder_ssm" {
  count = length(local.builder_managed_ssm_services) == 0 ? 0 : 1
  id    = var.builder_network.private_ssm_subnet_id
  lifecycle {
    postcondition {
      condition     = self.owner_id == var.account_id && self.vpc_id == var.builder_network.vpc_id && !self.map_public_ip_on_launch
      error_message = "The SSM endpoint subnet must be private and owned by the selected VPC/account."
    }
  }
}

resource "aws_security_group" "builder_ssm" {
  count       = length(local.builder_managed_ssm_services) == 0 ? 0 : 1
  name        = "${local.name}-ssm"
  description = "Private SSM endpoints for the isolated GitLab AMI builder"
  vpc_id      = var.builder_network.vpc_id
  # Ingress belongs exclusively to the standalone rule below. An explicit
  # empty inline list would delete that rule again on the next refresh/apply.
  egress = []
  tags   = local.tags
}

resource "aws_vpc_endpoint" "builder_ssm" {
  for_each          = local.builder_managed_ssm_services
  vpc_id            = var.builder_network.vpc_id
  service_name      = "com.amazonaws.${var.aws_region}.${each.key}"
  vpc_endpoint_type = "Interface"
  # Never redirect retained VPC clients to this builder-only endpoint policy.
  # The disposable builder receives these endpoints through its SSM config.
  private_dns_enabled = false
  subnet_ids          = [data.aws_subnet.builder_ssm[0].id]
  security_group_ids  = [aws_security_group.builder_ssm[0].id]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow", Principal = "*", Action = "${each.key}:*", Resource = "*"
      Condition = { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::${var.account_id}:role/${local.name}" } }
    }]
  })
  tags = merge(local.tags, { Name = "${local.name}-${each.key}" })
}

# Keys are service names, not newly generated ENI IDs. This preserves a complete
# first plan while AWS computes the one interface in the selected subnet.
data "aws_network_interface" "managed_builder_endpoint" {
  for_each = local.builder_managed_ssm_services
  id       = one(aws_vpc_endpoint.builder_ssm[each.key].network_interface_ids)
}

resource "aws_vpc_security_group_ingress_rule" "builder_managed_ssm" {
  count                        = length(local.builder_managed_ssm_services) == 0 ? 0 : 1
  security_group_id            = aws_security_group.builder_ssm[0].id
  referenced_security_group_id = aws_security_group.image_builder[0].id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  description                  = "HTTPS from the isolated GitLab AMI builder"
  tags                         = local.tags
}

output "builder_ssm_endpoint_ids" {
  value = { for service, endpoint in aws_vpc_endpoint.builder_ssm : service => endpoint.id }
}
