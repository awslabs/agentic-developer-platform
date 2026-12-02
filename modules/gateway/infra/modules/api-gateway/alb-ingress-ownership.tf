# EKS Auto Mode owns the ManagedLBSecurityGroup rules. A Terraform source-SG
# rule does not restrict the existing controller-owned 0.0.0.0/0:80 permission
# on the internal ALB, and the controller removes it on reconciliation.
# Other owners and separately owned shared-backend rules remain unchanged.
# No custom security-group annotation or CIDR permission is introduced here.

data "aws_security_group" "edge_ingress" {
  for_each = toset(var.alb_security_group_ids)
  id       = each.value
}

locals {
  alb_auto_frontend_groups = {
    for id, group in data.aws_security_group.edge_ingress : id => group
    if lookup(group.tags, "ingress.eks.amazonaws.com/resource", "") == "ManagedLBSecurityGroup"
  }
}

# The security-group data source has no ingress attribute. Read native rules so
# the existing permission is proved from the provider's actual EC2 response.
data "aws_vpc_security_group_rules" "edge_frontend" {
  for_each = local.alb_auto_frontend_groups
  filter {
    name   = "group-id"
    values = [each.key]
  }
}

data "aws_vpc_security_group_rule" "edge_frontend" {
  for_each               = toset(flatten([for group in data.aws_vpc_security_group_rules.edge_frontend : group.ids]))
  security_group_rule_id = each.key
}

data "aws_lb" "edge_ingress" {
  count = length(var.alb_security_group_ids) > 0 ? 1 : 0
  arn   = var.internal_alb_arn

  lifecycle {
    postcondition {
      condition = alltrue([for id, group in local.alb_auto_frontend_groups : try(alltrue([
        var.eks_cluster_name != "",
        group.tags["eks:eks-cluster-name"] == var.eks_cluster_name,
        group.tags["ingress.eks.amazonaws.com/stack"] == "adp-gateway/bedrockgateway",
        group.vpc_id == var.vpc_id,
        group.arn == "arn:${split(":", var.internal_alb_arn)[1]}:ec2:${var.aws_region}:${split(":", var.internal_alb_arn)[4]}:security-group/${id}",
        self.internal,
        self.load_balancer_type == "application",
        self.vpc_id == var.vpc_id,
        self.tags["eks:eks-cluster-name"] == var.eks_cluster_name,
        self.tags["ingress.eks.amazonaws.com/stack"] == "adp-gateway/bedrockgateway",
        toset(self.security_groups) == toset(var.alb_security_group_ids),
        anytrue([for rule in data.aws_vpc_security_group_rule.edge_frontend :
          rule.security_group_id == id && !rule.is_egress && rule.ip_protocol == "tcp" &&
          rule.from_port == 80 && rule.to_port == 80 && rule.cidr_ipv4 == "0.0.0.0/0"
        ])
      ]), false)])
      error_message = "Cannot retire Auto Mode frontend ingress without exact original private-ALB ownership and its existing controller-owned tcp80 permission. No access is broadened automatically."
    }
  }
}

locals {
  # Keep historical indexes as keys. Explicit moved blocks preserve every
  # retained native rule ID; excluding one key never renumbers other rules.
  # Reading the checked ALB also prevents selecting ownership from deferred data.
  alb_owned_ingress_groups = {
    for index, group in var.alb_security_group_ids : tostring(index) => group
    if try(data.aws_lb.edge_ingress[0].arn != "", false) && !contains(keys(local.alb_auto_frontend_groups), group)
  }
}

# The separate internal-plane Ingress has the same Auto Mode ownership. Shared
# groups remain covered by the edge rules; only the historically unique list
# supplies internal rule indexes. Keep the full list for attachment verification.
data "aws_security_group" "internal_ingress" {
  for_each = toset(var.internal_plane_alb_security_group_ids)
  id       = each.value
}

locals {
  internal_alb_auto_frontend_groups = {
    for id, group in data.aws_security_group.internal_ingress : id => group
    if contains(local.internal_plane_only_sg_ids, id) && lookup(group.tags, "ingress.eks.amazonaws.com/resource", "") == "ManagedLBSecurityGroup"
  }
}

data "aws_vpc_security_group_rules" "internal_frontend" {
  for_each = local.internal_alb_auto_frontend_groups
  filter {
    name   = "group-id"
    values = [each.key]
  }
}

data "aws_vpc_security_group_rule" "internal_frontend" {
  for_each               = toset(flatten([for group in data.aws_vpc_security_group_rules.internal_frontend : group.ids]))
  security_group_rule_id = each.key
}

data "aws_lb" "internal_ingress" {
  count = length(local.internal_plane_only_sg_ids) > 0 ? 1 : 0
  arn   = local.internal_plane_alb_arn

  lifecycle {
    postcondition {
      condition = length(local.internal_alb_auto_frontend_groups) <= 1 && alltrue([for id, group in local.internal_alb_auto_frontend_groups : try(alltrue([
        var.eks_cluster_name != "",
        group.tags["eks:eks-cluster-name"] == var.eks_cluster_name,
        group.tags["ingress.eks.amazonaws.com/stack"] == "adp-gateway/bedrockgateway-internal",
        group.vpc_id == var.vpc_id,
        group.arn == "arn:${split(":", var.internal_plane_alb_arn)[1]}:ec2:${var.aws_region}:${split(":", var.internal_plane_alb_arn)[4]}:security-group/${id}",
        self.internal,
        self.load_balancer_type == "application",
        self.vpc_id == var.vpc_id,
        self.tags["eks:eks-cluster-name"] == var.eks_cluster_name,
        self.tags["ingress.eks.amazonaws.com/stack"] == "adp-gateway/bedrockgateway-internal",
        toset(self.security_groups) == toset(var.internal_plane_alb_security_group_ids),
        anytrue([for rule in data.aws_vpc_security_group_rule.internal_frontend :
          rule.security_group_id == id && !rule.is_egress && rule.ip_protocol == "tcp" &&
          rule.from_port == 80 && rule.to_port == 80 && rule.cidr_ipv4 == "0.0.0.0/0"
        ])
      ]), false)])
      error_message = "Cannot retire Auto Mode internal-plane frontend ingress without exact original private-ALB ownership and its existing controller-owned tcp80 permission. No access is broadened automatically."
    }
  }
}

locals {
  internal_plane_owned_ingress_groups = {
    for index, group in local.internal_plane_only_sg_ids : tostring(index) => group
    if try(data.aws_lb.internal_ingress[0].arn != "", false) && !contains(keys(local.internal_alb_auto_frontend_groups), group)
  }
}
