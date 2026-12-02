# Compute regions are independent of the registered EKS/WireGuard region.
# These opt-in resources stay in this connection's original Terraform state.
variable "aws_hybrid_execution" {
  description = "Prepared AWS Spot regions for the existing hybrid join path. No GPU instances are created here."
  type = object({
    product_role_name     = string
    ssh_source_ipv4_cidrs = set(string)
    regions = map(object({
      vpc_cidr           = string
      availability_zones = set(string)
      image_ids          = set(string)
      instance_types     = set(string)
    }))
  })
  default = null
  validation {
    condition = var.aws_hybrid_execution == null ? true : (
      can(regex("^ADP-Agent-[A-Za-z0-9+=,.@_-]+$", var.aws_hybrid_execution.product_role_name)) &&
      length(var.aws_hybrid_execution.regions) > 0 && length(var.aws_hybrid_execution.regions) <= 8 &&
      length(var.aws_hybrid_execution.ssh_source_ipv4_cidrs) > 0 &&
      alltrue([for cidr in var.aws_hybrid_execution.ssh_source_ipv4_cidrs : can(cidrnetmask(cidr)) && endswith(cidr, "/32")]) &&
      alltrue([for region, binding in var.aws_hybrid_execution.regions : (
        can(regex("^[a-z]{2}-[a-z]+-[0-9]$", region)) &&
        can(cidrnetmask(binding.vpc_cidr)) && endswith(binding.vpc_cidr, "/16") &&
        length(binding.availability_zones) > 0 && length(binding.availability_zones) <= 8 &&
        alltrue([for az in binding.availability_zones : can(regex("^${region}[a-z]$", az))]) &&
        length(binding.image_ids) > 0 && alltrue([for id in binding.image_ids : can(regex("^ami-[0-9a-f]{17}$", id))]) &&
        length(binding.instance_types) > 0 && alltrue([for kind in binding.instance_types : can(regex("^[a-z][a-z0-9-]*[0-9][a-z0-9-]*[.][a-z0-9]+$", kind))])
      )])
    )
    error_message = "Select at most eight commercial AWS regions with /16 IPv4 VPCs, exact regional AZs, pinned GPU images/types and SSH source /32 addresses."
  }
}

locals {
  aws_hybrid_regions = var.aws_hybrid_execution == null ? {} : var.aws_hybrid_execution.regions
  aws_hybrid_subnets = merge({}, [for region, binding in local.aws_hybrid_regions : {
    for az in binding.availability_zones : "${region}/${az}" => {
      region = region
      az     = az
      # Stable even if another AZ is added later: a -> 0, b -> 1, etc.
      cidr = cidrsubnet(binding.vpc_cidr, 8, index(split("", "abcdefghijklmnopqrstuvwxyz"), substr(az, length(az) - 1, 1)))
    }
  }]...)
  aws_hybrid_ssh_rules = merge({}, [for region in keys(local.aws_hybrid_regions) : {
    for cidr in var.aws_hybrid_execution.ssh_source_ipv4_cidrs : "${region}/${cidr}" => { region = region, cidr = cidr }
  }]...)
}

resource "aws_vpc" "aws_hybrid" {
  for_each             = local.aws_hybrid_regions
  region               = each.key
  cidr_block           = each.value.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "adp-superplane-${var.connection_name}-hybrid-${each.key}" }
  lifecycle {
    precondition {
      condition     = var.hybrid_execution == null ? false : var.hybrid_execution.product_role_name == var.aws_hybrid_execution.product_role_name
      error_message = "Regional AWS capacity must reuse this connection's existing hybrid execution identity and gateway."
    }
  }
}

resource "aws_internet_gateway" "aws_hybrid" {
  for_each = local.aws_hybrid_regions
  region   = each.key
  vpc_id   = aws_vpc.aws_hybrid[each.key].id
}

resource "aws_route_table" "aws_hybrid" {
  for_each = local.aws_hybrid_regions
  region   = each.key
  vpc_id   = aws_vpc.aws_hybrid[each.key].id
}

resource "aws_route" "aws_hybrid_internet" {
  for_each               = local.aws_hybrid_regions
  region                 = each.key
  route_table_id         = aws_route_table.aws_hybrid[each.key].id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.aws_hybrid[each.key].id
}

resource "aws_subnet" "aws_hybrid" {
  for_each                = local.aws_hybrid_subnets
  region                  = each.value.region
  vpc_id                  = aws_vpc.aws_hybrid[each.value.region].id
  availability_zone       = each.value.az
  cidr_block              = each.value.cidr
  map_public_ip_on_launch = true
}

resource "aws_route_table_association" "aws_hybrid" {
  for_each       = local.aws_hybrid_subnets
  region         = each.value.region
  subnet_id      = aws_subnet.aws_hybrid[each.key].id
  route_table_id = aws_route_table.aws_hybrid[each.value.region].id
}

resource "aws_security_group" "aws_hybrid" {
  for_each    = local.aws_hybrid_regions
  region      = each.key
  name        = "adp-superplane-${var.connection_name}-hybrid-${each.key}"
  description = "SkyPilot SSH to regional Spot nodes; cluster traffic uses WireGuard"
  vpc_id      = aws_vpc.aws_hybrid[each.key].id
}

resource "aws_vpc_security_group_ingress_rule" "aws_hybrid_ssh" {
  for_each          = local.aws_hybrid_ssh_rules
  region            = each.value.region
  security_group_id = aws_security_group.aws_hybrid[each.value.region].id
  cidr_ipv4         = each.value.cidr
  from_port         = 22
  to_port           = 22
  ip_protocol       = "tcp"
}

resource "aws_vpc_security_group_egress_rule" "aws_hybrid" {
  for_each          = local.aws_hybrid_regions
  region            = each.key
  security_group_id = aws_security_group.aws_hybrid[each.key].id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# SkyPilot's head/worker bootstrap precedes WireGuard and uses private regional
# addresses. Reuse the native path's same-group rule, never public ingress.
resource "aws_vpc_security_group_ingress_rule" "aws_hybrid_self" {
  for_each                     = local.aws_hybrid_regions
  region                       = each.key
  security_group_id            = aws_security_group.aws_hybrid[each.key].id
  referenced_security_group_id = aws_security_group.aws_hybrid[each.key].id
  ip_protocol                  = "-1"
}

# SkyPilot expects an existing instance profile. It intentionally grants no SSM
# or EKS permissions: nodeadm registers the machine using its scoped activation,
# in the cluster region, rather than the EC2 instance's automatic SSM identity.
resource "aws_iam_role" "aws_hybrid_node" {
  count = var.aws_hybrid_execution == null ? 0 : 1
  name  = "adp-superplane-${var.connection_name}-hybrid-node"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_instance_profile" "aws_hybrid_node" {
  count = var.aws_hybrid_execution == null ? 0 : 1
  name  = aws_iam_role.aws_hybrid_node[0].name
  role  = aws_iam_role.aws_hybrid_node[0].name
}

resource "aws_iam_policy" "aws_hybrid" {
  for_each = local.aws_hybrid_regions
  name     = "adp-superplane-${var.connection_name}-hybrid-${each.key}"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid = "RegionalExecutionReads", Effect = "Allow", Resource = "*"
        Action = [
          "ec2:DescribeInstances", "ec2:DescribeImages", "ec2:DescribeInstanceTypes",
          "ec2:DescribeInstanceTypeOfferings", "ec2:DescribeSpotPriceHistory",
          "ec2:DescribeAvailabilityZones", "ec2:DescribeRegions", "ec2:DescribeKeyPairs",
          "ec2:DescribeVolumes", "ec2:DescribeTags", "ec2:DescribeSpotInstanceRequests",
          "ec2:DescribeRouteTables", "ec2:DescribeInternetGateways", "ec2:DescribeAddresses",
          "ec2:DescribeVpcs", "ec2:DescribeSubnets", "ec2:DescribeSecurityGroups", "ec2:DescribeNetworkInterfaces"
        ]
        Condition = { StringEquals = { "aws:RequestedRegion" = each.key } }
      },
      {
        Sid      = "SelectedNodeIdentity", Effect = "Allow", Action = "iam:GetInstanceProfile"
        Resource = aws_iam_instance_profile.aws_hybrid_node[0].arn
      },
      {
        Sid       = "SelectedNodePassRole", Effect = "Allow", Action = "iam:PassRole"
        Resource  = aws_iam_role.aws_hybrid_node[0].arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
      {
        Sid = "LaunchSelectedResources", Effect = "Allow", Action = "ec2:RunInstances"
        Resource = concat(
          [for id in each.value.image_ids : "arn:aws:ec2:${each.key}::image/${id}"],
          [for key, subnet in aws_subnet.aws_hybrid : subnet.arn if local.aws_hybrid_subnets[key].region == each.key],
          [aws_security_group.aws_hybrid[each.key].arn, "arn:aws:ec2:${each.key}:${var.account_id}:key-pair/*"]
        )
      },
      {
        Sid      = "LaunchTaggedSpotInstance", Effect = "Allow", Action = "ec2:RunInstances"
        Resource = "arn:aws:ec2:${each.key}:${var.account_id}:instance/*"
        Condition = {
          StringEquals = { "ec2:InstanceType" = each.value.instance_types, "ec2:InstanceMarketType" = "spot" }
          StringLike   = { "aws:RequestTag/superplane-capacity" = "sp-*" }
        }
      },
      {
        Sid       = "LaunchTaggedStorageAndNetwork", Effect = "Allow", Action = "ec2:RunInstances"
        Resource  = [for kind in ["volume", "network-interface", "spot-instances-request"] : "arn:aws:ec2:${each.key}:${var.account_id}:${kind}/*"]
        Condition = { StringLike = { "aws:RequestTag/superplane-capacity" = "sp-*" } }
      },
      {
        Sid       = "TagAtLaunch", Effect = "Allow", Action = "ec2:CreateTags"
        Resource  = [for kind in ["instance", "volume", "network-interface", "spot-instances-request"] : "arn:aws:ec2:${each.key}:${var.account_id}:${kind}/*"]
        Condition = { StringEquals = { "ec2:CreateAction" = "RunInstances" } }
      },
      {
        Sid      = "TagOwnedSkyPilotHead", Effect = "Allow", Action = "ec2:CreateTags"
        Resource = "arn:aws:ec2:${each.key}:${var.account_id}:instance/*"
        Condition = {
          StringLike   = { "ec2:ResourceTag/superplane-capacity" = "sp-*" }
          StringEquals = { "aws:RequestTag/superplane-capacity" = "$${aws:ResourceTag/superplane-capacity}" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = [
            "Name", "ray-cluster-name", "ray-node-type", "skypilot-cluster-name", "skypilot-user", "skypilot-head-node",
            "superplane-binding-version", "superplane-profile", "superplane-max-gpus-per-node", "superplane-image",
            "superplane-capacity", "superplane-approved-regions", "superplane-vpc", "superplane-subnets",
            "superplane-region", "superplane-account", "superplane-disk-gb", "superplane-spot-only",
            "superplane-security-group", "superplane-node-count", "superplane-org",
            "superplane-workspace", "superplane-operation", "superplane-allocation"
          ] }
        }
      },
      {
        Sid       = "TerminateOwnedCapacity", Effect = "Allow", Action = "ec2:TerminateInstances"
        Resource  = "arn:aws:ec2:${each.key}:${var.account_id}:instance/*"
        Condition = { StringLike = { "ec2:ResourceTag/superplane-capacity" = "sp-*" } }
      },
      {
        Sid       = "SkyPilotPublicKey", Effect = "Allow", Action = ["ec2:ImportKeyPair", "ec2:CreateKeyPair"]
        Resource  = "arn:aws:ec2:${each.key}:${var.account_id}:key-pair/*"
        Condition = { StringLike = { "ec2:KeyPairName" = "sky-key-*" } }
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "aws_hybrid" {
  for_each   = local.aws_hybrid_regions
  role       = var.aws_hybrid_execution.product_role_name
  policy_arn = aws_iam_policy.aws_hybrid[each.key].arn
}

output "aws_hybrid_region_bindings" {
  description = "Installed network/identity candidates, not capacity proof. Select one pinned image per profile."
  value = { for region, binding in local.aws_hybrid_regions : region => {
    region            = region
    image_ids         = sort(tolist(binding.image_ids))
    instance_types    = sort(tolist(binding.instance_types))
    vpc_name          = aws_vpc.aws_hybrid[region].tags.Name
    vpc_id            = aws_vpc.aws_hybrid[region].id
    security_group    = aws_security_group.aws_hybrid[region].name
    security_group_id = aws_security_group.aws_hybrid[region].id
    subnet_ids        = sort([for key, subnet in aws_subnet.aws_hybrid : subnet.id if local.aws_hybrid_subnets[key].region == region])
    instance_profile  = aws_iam_instance_profile.aws_hybrid_node[0].name
  } }
}
