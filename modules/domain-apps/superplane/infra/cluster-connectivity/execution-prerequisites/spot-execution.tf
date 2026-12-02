# Optional, existing-cluster Spot execution. CloudFormation continues to own the
# Product role and its trust; this module owns only the additional scoped policy.
variable "spot_execution" {
  type = object({
    product_role_name      = string
    management_oidc_issuer = string
    ssh_source_ipv4_cidrs  = set(string)
    image_ids              = set(string)
    subnet_ids             = set(string)
    instance_types         = set(string)
  })
  default = null
  validation {
    condition = var.spot_execution == null ? true : (
      can(regex("^ADP-Agent-[A-Za-z0-9+=,.@_-]+$", var.spot_execution.product_role_name)) &&
      can(regex("^https://oidc\\.eks\\.[a-z0-9-]+\\.amazonaws\\.com/id/[A-F0-9]{32}$", var.spot_execution.management_oidc_issuer)) &&
      length(var.spot_execution.image_ids) > 0 && length(var.spot_execution.subnet_ids) > 0 &&
      length(var.spot_execution.instance_types) > 0 && length(var.spot_execution.ssh_source_ipv4_cidrs) > 0 &&
      alltrue([for cidr in var.spot_execution.ssh_source_ipv4_cidrs : can(cidrhost(cidr, 0)) && endswith(cidr, "/32")]) &&
      alltrue([for id in var.spot_execution.image_ids : can(regex("^ami-[0-9a-f]{17}$", id))]) &&
      alltrue([for id in var.spot_execution.subnet_ids : can(regex("^subnet-[0-9a-f]{17}$", id))])
    )
    error_message = "Use an exact Product role, EKS issuer, pinned images/subnets/types and SSH source /32 addresses."
  }
}

resource "aws_iam_openid_connect_provider" "skypilot" {
  count          = var.spot_execution == null ? 0 : 1
  url            = var.spot_execution.management_oidc_issuer
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_security_group" "spot" {
  count       = var.spot_execution == null ? 0 : 1
  name        = "adp-superplane-${var.connection_name}-spot"
  description = "Registered Superplane Spot nodes"
  vpc_id      = data.aws_eks_cluster.target.vpc_config[0].vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "spot_ssh" {
  for_each          = var.spot_execution == null ? toset([]) : var.spot_execution.ssh_source_ipv4_cidrs
  security_group_id = aws_security_group.spot[0].id
  cidr_ipv4         = each.value
  from_port         = 22
  to_port           = 22
  ip_protocol       = "tcp"
}
resource "aws_vpc_security_group_ingress_rule" "spot_self" {
  count                        = var.spot_execution == null ? 0 : 1
  security_group_id            = aws_security_group.spot[0].id
  referenced_security_group_id = aws_security_group.spot[0].id
  ip_protocol                  = "-1"
}
resource "aws_vpc_security_group_ingress_rule" "spot_kubelet" {
  count                        = var.spot_execution == null ? 0 : 1
  security_group_id            = aws_security_group.spot[0].id
  referenced_security_group_id = data.aws_eks_cluster.target.vpc_config[0].cluster_security_group_id
  from_port                    = 10250
  to_port                      = 10250
  ip_protocol                  = "tcp"
}
resource "aws_vpc_security_group_ingress_rule" "spot_api" {
  count                        = var.spot_execution == null ? 0 : 1
  security_group_id            = data.aws_eks_cluster.target.vpc_config[0].cluster_security_group_id
  referenced_security_group_id = aws_security_group.spot[0].id
  from_port                    = 443
  to_port                      = 443
  ip_protocol                  = "tcp"
}
resource "aws_vpc_security_group_egress_rule" "spot" {
  count             = var.spot_execution == null ? 0 : 1
  security_group_id = aws_security_group.spot[0].id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_iam_role_policy" "spot" {
  count = var.spot_execution == null ? 0 : 1
  role  = var.spot_execution.product_role_name
  name  = "SuperplaneRegisteredSpotExecution"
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
          "ec2:DescribeRouteTables", "ec2:DescribeInternetGateways", "ec2:DescribeAddresses"
        ]
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Sid    = "SelectedNodeIdentity", Effect = "Allow"
        Action = ["iam:GetInstanceProfile"], Resource = aws_iam_instance_profile.node.arn
      },
      {
        Sid       = "SelectedNodePassRole", Effect = "Allow"
        Action    = "iam:PassRole", Resource = aws_iam_role.node.arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
      {
        Sid    = "SelectedNodeAccess", Effect = "Allow"
        Action = "eks:DescribeAccessEntry", Resource = aws_eks_access_entry.node.access_entry_arn
      },
      {
        Sid = "LaunchSelectedResources", Effect = "Allow", Action = "ec2:RunInstances"
        Resource = concat(
          [for id in var.spot_execution.image_ids : "arn:aws:ec2:${var.region}::image/${id}"],
          [for id in var.spot_execution.subnet_ids : "arn:aws:ec2:${var.region}:${var.account_id}:subnet/${id}"],
          [aws_security_group.spot[0].arn, "arn:aws:ec2:${var.region}:${var.account_id}:key-pair/*"]
        )
      },
      {
        Sid      = "LaunchTaggedSpotInstance", Effect = "Allow", Action = "ec2:RunInstances"
        Resource = "arn:aws:ec2:${var.region}:${var.account_id}:instance/*"
        Condition = {
          StringEquals = { "ec2:InstanceType" = var.spot_execution.instance_types, "ec2:InstanceMarketType" = "spot" }
          StringLike   = { "aws:RequestTag/superplane-capacity" = "sp-*" }
        }
      },
      {
        Sid       = "LaunchTaggedStorageAndNetwork", Effect = "Allow", Action = "ec2:RunInstances"
        Resource  = [for kind in ["volume", "network-interface", "spot-instances-request"] : "arn:aws:ec2:${var.region}:${var.account_id}:${kind}/*"]
        Condition = { StringLike = { "aws:RequestTag/superplane-capacity" = "sp-*" } }
      },
      {
        Sid       = "TagAtLaunch", Effect = "Allow", Action = "ec2:CreateTags"
        Resource  = [for kind in ["instance", "volume", "network-interface", "spot-instances-request"] : "arn:aws:ec2:${var.region}:${var.account_id}:${kind}/*"]
        Condition = { StringEquals = { "ec2:CreateAction" = "RunInstances" } }
      },
      {
        # SkyPilot updates head/state tags by resending the existing tag set.
        # Keep capacity ownership unchanged and refuse arbitrary new tag keys.
        Sid      = "TagOwnedSkyPilotHead", Effect = "Allow", Action = "ec2:CreateTags"
        Resource = "arn:aws:ec2:${var.region}:${var.account_id}:instance/*"
        Condition = {
          StringLike = { "ec2:ResourceTag/superplane-capacity" = "sp-*" }
          StringEquals = {
            "aws:RequestTag/superplane-capacity" = "$${aws:ResourceTag/superplane-capacity}"
          }
          "ForAllValues:StringEquals" = {
            "aws:TagKeys" = [
              "Name", "ray-cluster-name", "ray-node-type", "skypilot-cluster-name", "skypilot-user", "skypilot-head-node",
              "superplane-binding-version", "superplane-profile", "superplane-max-gpus-per-node", "superplane-image",
              "superplane-capacity", "superplane-approved-regions", "superplane-vpc", "superplane-subnets",
              "superplane-region", "superplane-account", "superplane-disk-gb", "superplane-spot-only",
              "superplane-security-group", "superplane-node-count"
            ]
          }
        }
      },
      {
        Sid       = "TerminateOwnedCapacity", Effect = "Allow", Action = "ec2:TerminateInstances"
        Resource  = "arn:aws:ec2:${var.region}:${var.account_id}:instance/*"
        Condition = { StringLike = { "ec2:ResourceTag/superplane-capacity" = "sp-*" } }
      },
      {
        Sid       = "SkyPilotPublicKey", Effect = "Allow", Action = ["ec2:ImportKeyPair", "ec2:CreateKeyPair"]
        Resource  = "arn:aws:ec2:${var.region}:${var.account_id}:key-pair/*"
        Condition = { StringLike = { "ec2:KeyPairName" = "sky-key-*" } }
      }
    ]
  })
}

output "spot_execution_configuration" {
  value = var.spot_execution == null ? null : {
    security_group_id   = aws_security_group.spot[0].id
    security_group_name = aws_security_group.spot[0].name
    oidc_issuer         = trimprefix(var.spot_execution.management_oidc_issuer, "https://")
    instance_profile    = aws_iam_instance_profile.node.name
  }
}
