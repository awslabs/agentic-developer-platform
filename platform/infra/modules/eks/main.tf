# Data sources
data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

# Live membership, not caller-supplied subnet IDs, establishes which exhausted
# subnets may be retained. This independent read has no dependency on the
# managed cluster resource and is omitted on a fresh install.
data "aws_eks_cluster" "capacity_existing" {
  count = var.capacity_existing_cluster == "" ? 0 : 1
  name  = var.capacity_existing_cluster
  lifecycle {
    postcondition {
      condition     = self.vpc_config[0].vpc_id == var.vpc_id
      error_message = "The existing capacity cluster must be in the target VPC."
    }
  }
}

# ---------------------------------------------------------------------------
# Additional existing private capacity subnets (#5830)
# ---------------------------------------------------------------------------
# The cluster's original subnets can run out of private IP addresses, at which
# point the CNI fails every new pod with "failed to assign an IP address to
# container" and nothing new can be scheduled. Auto Mode's AWS-managed `default`
# NodeClass draws its subnets from the cluster's own resourcesVpcConfig.subnetIds
# (its managed subnet selectors must not be edited directly), so widening the
# cluster's subnet set is the supported way to give new nodes more addresses.
# UpdateClusterConfig permits exactly that on a live cluster — same VPC, >= 2 AZs
# — and the provider plans it as an in-place vpc_config update, not a rebuild.
#
# ADDITIVE by construction: var.private_subnet_ids is always the head of the
# list, so the original subnets can never be dropped by this input, and an empty
# map (the default) reproduces today's subnet set exactly.
locals {
  # Taken from the CHECKED data source, never from the raw variable. That is what
  # puts the subnet postconditions below UPSTREAM of the cluster: the ids the
  # cluster is planned with are produced by the read that checks them, so no plan
  # can reach the cluster while skipping the checks. Consuming
  # var.additional_private_subnet_ids_by_az here instead would leave both reads
  # off the cluster's dependency graph, and a plan targeting only the cluster
  # (which is how this change is rolled out) would prune them and accept an
  # unchecked subnet in silence. The routing read is bound through the cluster's
  # depends_on for the same reason.
  # Keep the historic data address for the first entry in each AZ. Additional
  # entries get their own checked read; no subnet is dropped to fit a map key.
  additional_private_subnets = try(merge({}, [
    for zone, entries in var.additional_private_subnet_ids_by_az : {
      for index, id in try(tolist(entries), [tostring(entries)]) :
      (index == 0 ? zone : "${zone}/${id}") => { id = id, zone = zone }
    }
  ]...), {})
  additional_private_subnet_ids = [
    for key in sort(keys(local.additional_private_subnets)) : data.aws_subnet.additional_private[key].id
  ]

  # Order matters for plan stability, not for behaviour: existing subnets first
  # (so a diff reads as "+ added"), then additions in a deterministic AZ order.
  cluster_subnet_ids = concat(var.private_subnet_ids, local.additional_private_subnet_ids)

  # The AWS provider treats an omitted remote_network_config as removal after
  # refresh. Reuse the existing exact-cluster read so routine updates retain
  # networks installed by an application. Explicit input remains authoritative.
  existing_remote_networks = var.capacity_existing_cluster == "" ? [] : data.aws_eks_cluster.capacity_existing[0].remote_network_config
  remote_node_cidrs = var.remote_network_config != null ? var.remote_network_config.remote_node_cidrs : toset(flatten([
    for config in local.existing_remote_networks : [for network in config.remote_node_networks : network.cidrs]
  ]))
  remote_pod_cidrs = var.remote_network_config != null ? var.remote_network_config.remote_pod_cidrs : toset(flatten([
    for config in local.existing_remote_networks : [for network in config.remote_pod_networks : network.cidrs]
  ]))
}

# Read each supplied subnet and REFUSE the plan unless it is genuinely safe to
# add. These are diagnostic observations in an issue until proven against the
# live account, so every property the caller asserts is checked here rather than
# trusted: a subnet pasted from another VPC, a public subnet, or one in an
# unexpected zone each turn an additive capacity fix into an outage or a silent
# loss of zone coverage. Data sources + postconditions, so this adds no managed
# resource to the plan and fails during plan, before anything is applied.
data "aws_subnet" "additional_private" {
  for_each = local.additional_private_subnets

  id = each.value.id

  lifecycle {
    postcondition {
      condition     = self.vpc_id == var.vpc_id
      error_message = "additional_private_subnet_ids_by_az names a subnet that is not in this cluster's VPC; EKS cannot use a subnet from another VPC."
    }

    postcondition {
      condition     = self.availability_zone == each.value.zone
      error_message = "additional_private_subnet_ids_by_az names a subnet that is not in the availability zone it is keyed by; fix the key or the subnet id rather than losing zone coverage."
    }

    postcondition {
      condition     = !self.map_public_ip_on_launch
      error_message = "additional_private_subnet_ids_by_az names a subnet that assigns public IPs on launch; cluster capacity subnets must be private."
    }

    postcondition {
      # Empty list = check skipped (see private_subnet_availability_zones). When
      # supplied, the added subnet must share a zone with existing capacity, so
      # an addition widens the zones the cluster already runs in instead of
      # introducing an unreviewed one.
      condition     = length(var.private_subnet_availability_zones) == 0 || contains(var.private_subnet_availability_zones, self.availability_zone)
      error_message = "additional_private_subnet_ids_by_az names a subnet in an availability zone this cluster has no existing private subnet in."
    }

    postcondition {
      # EKS requires at least 6 available addresses in every subnet handed to a
      # cluster (16 recommended), so a subnet below that is rejected by the API and
      # would fail the update rather than relieve anything.
      #
      # POINT-IN-TIME ONLY. This is read at plan time and free addresses move on
      # their own as pods come and go, so it catches an obviously unsuitable subnet
      # -- it does NOT establish that capacity will still be there at apply. Recheck
      # immediately before rollout: docs/runbooks/eks-pod-ip-exhaustion.md §5.4.
      # Retaining an exhausted live subnet cannot be gated on it first becoming
      # non-exhausted. New additions still need the full minimum; a failed or
      # wrong-cluster read cannot manufacture retained membership.
      condition = self.available_ip_address_count >= 6 || contains(
        try(data.aws_eks_cluster.capacity_existing[0].vpc_config[0].subnet_ids, []), self.id
      )
      error_message = "A new additional capacity subnet has fewer than 6 available IP addresses; retain exhausted live subnets but choose new capacity with comfortable headroom (16+)."
    }
  }
}

# Routing check, separate from the subnet read because it needs the subnet's
# associated route table. A subnet whose default route is an internet gateway is
# a public subnet however it is tagged, and a subnet with no 0.0.0.0/0 route at
# all cannot pull images or reach the control plane, so nodes launched there
# would fail to join instead of relieving the exhaustion.
data "aws_route_table" "additional_private" {
  for_each = local.additional_private_subnets

  subnet_id = each.value.id

  lifecycle {
    postcondition {
      condition = length([
        for route in self.routes : route
        if route.cidr_block == "0.0.0.0/0" && route.nat_gateway_id != ""
      ]) > 0
      error_message = "additional_private_subnet_ids_by_az names a subnet whose route table has no 0.0.0.0/0 route via a NAT gateway; nodes there could not reach the control plane or pull images."
    }

    postcondition {
      condition = length([
        for route in self.routes : route
        if route.cidr_block == "0.0.0.0/0" && route.gateway_id != ""
      ]) == 0
      error_message = "additional_private_subnet_ids_by_az names a subnet routed to an internet gateway; that is a public subnet and must not carry cluster capacity."
    }
  }
}

# KMS Key for EKS secrets encryption
resource "aws_kms_key" "eks_secrets" {
  description             = "${var.name_prefix}-eks-secrets"
  deletion_window_in_days = 7
  enable_key_rotation     = true

  tags = merge(var.common_tags, {
    Name    = "${var.name_prefix}-kms-eks-secrets"
    Service = "kms"
    Purpose = "eks-secrets-encryption"
  })
}

# KMS Key Alias for easier identification
resource "aws_kms_alias" "eks_secrets" {
  name          = "alias/${var.name_prefix}-eks-secrets"
  target_key_id = aws_kms_key.eks_secrets.key_id
}

# EKS Cluster with Auto Mode
resource "aws_eks_cluster" "main" {
  name     = "${var.name_prefix}-eks-cluster"
  role_arn = var.eks_cluster_role_arn
  version  = var.cluster_version

  # Required for EKS Auto Mode
  bootstrap_self_managed_addons = false

  access_config {
    authentication_mode                         = "API_AND_CONFIG_MAP"
    bootstrap_cluster_creator_admin_permissions = var.bootstrap_cluster_creator_admin_permissions
  }

  # This is a creation-only setting. Preserve both true and false on older
  # clusters; hardcoding either value can replace installations using the other.
  lifecycle {
    ignore_changes = [access_config[0].bootstrap_cluster_creator_admin_permissions]
  }

  vpc_config {
    # var.private_subnet_ids plus any reviewed additional existing capacity
    # subnets (#5830). Additive: the original subnets always remain. See the
    # locals block at the top of this file.
    subnet_ids              = local.cluster_subnet_ids
    endpoint_private_access = var.endpoint_private_access
    endpoint_public_access  = var.endpoint_public_access
    public_access_cidrs     = var.eks_public_access_cidrs
    security_group_ids      = [var.eks_security_group_id]
  }

  dynamic "remote_network_config" {
    for_each = length(local.remote_node_cidrs) + length(local.remote_pod_cidrs) > 0 ? [true] : []
    content {
      dynamic "remote_node_networks" {
        for_each = length(local.remote_node_cidrs) > 0 ? [local.remote_node_cidrs] : []
        content { cidrs = remote_node_networks.value }
      }
      dynamic "remote_pod_networks" {
        for_each = length(local.remote_pod_cidrs) > 0 ? [local.remote_pod_cidrs] : []
        content { cidrs = remote_pod_networks.value }
      }
    }
  }

  # Enable EKS secrets encryption with KMS
  encryption_config {
    provider {
      key_arn = aws_kms_key.eks_secrets.arn
    }
    resources = ["secrets"]
  }

  # EKS Auto Mode — AWS manages compute, networking, and storage
  compute_config {
    enabled       = true
    node_pools    = ["general-purpose"]
    node_role_arn = var.node_group_role_arn
  }

  kubernetes_network_config {
    elastic_load_balancing {
      enabled = true
    }
  }

  storage_config {
    block_storage {
      enabled = true
    }
  }

  # Enable logging
  enabled_cluster_log_types = ["api", "audit", "authenticator", "controllerManager", "scheduler"]

  # The route-table read yields no value the cluster consumes, so unlike the
  # subnet read it cannot enter the graph through subnet_ids. Without this edge a
  # plan targeting only the cluster prunes it and applies an internet-gateway-routed
  # or unrouted subnet unchecked. depends_on is what keeps its postconditions
  # upstream of the cluster in a targeted plan (#5830).
  depends_on = [aws_kms_key.eks_secrets, data.aws_route_table.additional_private]

  tags = merge(var.common_tags, {
    Name                                                   = "${var.name_prefix}-eks-cluster"
    "kubernetes.io/cluster/${var.name_prefix}-eks-cluster" = "owned"
  })
}

# OIDC Provider for IRSA (IAM Roles for Service Accounts)
data "tls_certificate" "cluster" {
  url = aws_eks_cluster.main.identity[0].oidc[0].issuer
}

resource "aws_iam_openid_connect_provider" "cluster" {
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = [data.tls_certificate.cluster.certificates[0].sha1_fingerprint]
  url             = aws_eks_cluster.main.identity[0].oidc[0].issuer

  tags = merge(var.common_tags, {
    Name = "${var.name_prefix}-eks-oidc"
  })
}

# Access entries + cluster-admin policy for operators/CI.
# Without these, Kubernetes provider calls below fail with Unauthorized on
# first apply because the cluster creator isn't auto-granted system:masters
# in API auth mode.
resource "aws_eks_access_entry" "admins" {
  for_each      = toset(var.cluster_admin_principal_arns)
  cluster_name  = aws_eks_cluster.main.name
  principal_arn = each.key
  type          = "STANDARD"

  # Match agent-factory/infra's runner entry and provider default tags (#5006).
  # Only that shared principal gets these overrides; other operator entries
  # retain platform tags and visible drift. All access grants remain managed.
  tags = each.key == "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${var.name_prefix}-agent-runner-role" ? {
    Module = "agent-factory"
    Name   = "adp-${var.environment}-agent-runner-access"
    Owner  = "agent-team"
  } : {}
}

resource "aws_eks_access_policy_association" "admins" {
  for_each      = aws_eks_access_entry.admins
  cluster_name  = aws_eks_cluster.main.name
  principal_arn = each.value.principal_arn
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"

  access_scope {
    type = "cluster"
  }
}

# Propagation barrier: EKS access-entry authorizer takes a few seconds to
# propagate after the policy association completes. Without this wait, the
# Kubernetes provider's first requests (namespace/clusterrole creation) hit
# "forbidden" on a fresh-account first-apply. See issue #2904.
resource "time_sleep" "wait_for_access_entry" {
  depends_on      = [aws_eks_access_policy_association.admins]
  create_duration = "30s"
}

# Kubernetes Namespace for Gateway Service
# Note: This namespace is also defined in k8s/namespace.yaml for the deploy workflow.
# Terraform creates it here to ensure the service account can be created.
# kubectl apply -f k8s/namespace.yaml is idempotent and won't conflict.
resource "kubernetes_namespace" "bedrockgw" {
  metadata {
    name = "bedrockgw"
    labels = {
      "app.kubernetes.io/name"    = "bedrockgateway"
      "app.kubernetes.io/part-of" = "bedrock-gateway"
    }
  }

  depends_on = [
    aws_eks_cluster.main,
    time_sleep.wait_for_access_entry,
  ]
}

# Root-based clean-room eval pods are isolated from the gateway namespace so
# restricted Pod Security Admission can be enforced there without breaking the
# stock-image provisioning those evals perform at runtime.
resource "kubernetes_namespace" "gateway_evals" {
  metadata {
    name = "adp-gateway-evals"
    labels = {
      "app.kubernetes.io/managed-by"               = "terraform"
      "app.kubernetes.io/part-of"                  = "adp"
      "app.kubernetes.io/component"                = "gateway-evals"
      "pod-security.kubernetes.io/enforce"         = "baseline"
      "pod-security.kubernetes.io/enforce-version" = "latest"
      "pod-security.kubernetes.io/warn"            = "restricted"
      "pod-security.kubernetes.io/warn-version"    = "latest"
      "pod-security.kubernetes.io/audit"           = "restricted"
      "pod-security.kubernetes.io/audit-version"   = "latest"
    }
  }

  depends_on = [
    aws_eks_cluster.main,
    time_sleep.wait_for_access_entry,
  ]
}

# IRSA Role for Gateway Service — trusts the EKS OIDC provider
# This role is created here (not in the IAM module) because it depends on
# the OIDC provider which is created after the EKS cluster.
locals {
  oidc_issuer = replace(aws_eks_cluster.main.identity[0].oidc[0].issuer, "https://", "")
}

resource "aws_iam_role" "tools_facade_irsa" {
  permissions_boundary = var.automation_permissions_boundary_arn
  name                 = "${var.name_prefix}-role-tools-facade"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.cluster.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = {
        "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
        "${local.oidc_issuer}:sub" = "system:serviceaccount:adp-gateway:tools-facade"
      } }
    }]
  })
  tags = merge(var.common_tags, { Purpose = "tools-facade-irsa" })
}

resource "aws_iam_role_policy" "tools_facade_invoke" {
  count = var.tools_agentcore_gateway_arn != "" ? 1 : 0
  name  = "${var.name_prefix}-policy-tools-facade-invoke"
  role  = aws_iam_role.tools_facade_irsa.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["bedrock-agentcore:InvokeGateway"]
      Resource = var.tools_agentcore_gateway_arn
    }]
  })
  lifecycle {
    precondition {
      condition     = startswith(var.tools_agentcore_gateway_arn, "arn:aws:bedrock-agentcore:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:gateway/")
      error_message = "Only the gateway in this EKS cluster's account and region may be invoked."
    }
  }
}

resource "aws_iam_role_policy" "tools_facade_authorize" {
  count = var.tools_internal_authorize_api_arn != "" ? 1 : 0
  name  = "${var.name_prefix}-policy-tools-facade-authorize"
  role  = aws_iam_role.tools_facade_irsa.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["execute-api:Invoke"]
      Resource = [var.tools_internal_authorize_api_arn, replace(var.tools_internal_authorize_api_arn, "/tools/authorize", "/tools/native-dispatch")]
    }]
  })
  lifecycle {
    precondition {
      condition     = startswith(var.tools_internal_authorize_api_arn, "arn:aws:execute-api:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:")
      error_message = "Only the internal tools route in this account and region may be invoked."
    }
  }
}

resource "aws_iam_role_policy" "tools_facade_executions" {
  count = var.tools_execution_table_arn != "" ? 1 : 0
  name  = "${var.name_prefix}-policy-tools-facade-executions"
  role  = aws_iam_role.tools_facade_irsa.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["dynamodb:ConditionCheckItem", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Scan"]
      Resource = var.tools_execution_table_arn
    }]
  })
  lifecycle {
    precondition {
      condition     = var.tools_execution_table_arn == "arn:aws:dynamodb:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:table/adp-tools-${var.environment}-executions"
      error_message = "Only this environment's tools execution table may be accessed."
    }
  }
}

resource "aws_iam_role" "tools_reconciler_irsa" {
  permissions_boundary = var.automation_permissions_boundary_arn
  name                 = "${var.name_prefix}-role-tools-reconciler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.cluster.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = {
        "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
        "${local.oidc_issuer}:sub" = "system:serviceaccount:adp-gateway:tools-facade-reconciler"
      } }
    }]
  })
  tags = merge(var.common_tags, { Purpose = "tools-reconciler-irsa" })
}

resource "aws_iam_role_policy" "tools_reconciler" {
  count = var.tools_execution_table_arn != "" ? 1 : 0
  name  = "${var.name_prefix}-policy-tools-reconciler"
  role  = aws_iam_role.tools_reconciler_irsa.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["dynamodb:Query"], Resource = "${var.tools_execution_table_arn}/index/cleanup-due" },
      { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:Scan"], Resource = var.tools_execution_table_arn }
    ]
  })
  lifecycle {
    precondition {
      condition     = var.tools_execution_table_arn == "arn:aws:dynamodb:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:table/adp-tools-${var.environment}-executions"
      error_message = "Only this environment's tools execution table may be reconciled."
    }
  }
}

resource "aws_iam_role_policy" "tools_reconciler_native_cleanup" {
  count = var.tools_internal_authorize_api_arn != "" ? 1 : 0
  name  = "${var.name_prefix}-policy-tools-reconciler-native-cleanup"
  role  = aws_iam_role.tools_reconciler_irsa.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["execute-api:Invoke"]
      Resource = replace(var.tools_internal_authorize_api_arn, "/tools/authorize", "/tools/native-cleanup")
    }]
  })
  lifecycle {
    precondition {
      condition     = startswith(var.tools_internal_authorize_api_arn, "arn:aws:execute-api:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:")
      error_message = "Only this environment's internal native cleanup route may be invoked."
    }
  }
}

resource "aws_iam_role" "gateway_service_irsa" {
  permissions_boundary = var.automation_permissions_boundary_arn
  name                 = "${var.name_prefix}-role-gateway-service"

  # Trust policy allows the gateway service account to assume this role via IRSA.
  # Issue #33: The gateway pods may run in either the "bedrockgw" namespace
  # (created by Terraform) or "adp-gateway" (created by kubectl/deploy scripts).
  # Use StringLike with both namespace patterns to support both deployments.
  #
  # Issue #5051 adds the second statement: the EKS Pod Identity service principal.
  # Pod identity delivers credentials through the EKS Auth API instead of a
  # projected OIDC token, so it needs its own trust statement — the federated
  # statement above does not cover it. Both are present deliberately: IRSA remains
  # the working path, and this statement makes the pod-identity path *possible*
  # without switching to it. A trust statement grants nothing on its own; an
  # association (below) is what actually delivers credentials. sts:TagSession is
  # required because the EKS Auth API tags the session with the cluster/namespace/
  # service-account it resolved, and without it every AssumeRole for pod identity
  # is denied.
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "GatewayIrsaWebIdentity"
        Effect = "Allow"
        Principal = {
          Federated = aws_iam_openid_connect_provider.cluster.arn
        }
        Action = "sts:AssumeRoleWithWebIdentity"
        Condition = {
          StringEquals = {
            "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
          }
          StringLike = {
            "${local.oidc_issuer}:sub" = [
              "system:serviceaccount:bedrockgw:gateway-service",
              "system:serviceaccount:adp-gateway:gateway-service"
            ]
          }
        }
      },
      {
        Sid    = "GatewayPodIdentity"
        Effect = "Allow"
        Principal = {
          Service = "pods.eks.amazonaws.com"
        }
        Action = ["sts:AssumeRole", "sts:TagSession"]
        Condition = {
          StringEquals = {
            "aws:RequestTag/eks-cluster-arn"            = aws_eks_cluster.main.arn
            "aws:RequestTag/kubernetes-namespace"       = ["bedrockgw", "adp-gateway"]
            "aws:RequestTag/kubernetes-service-account" = "gateway-service"
          }
        }
      }
    ]
  })

  tags = merge(var.common_tags, {
    Name    = "${var.name_prefix}-role-gateway-service"
    Service = "iam"
    Purpose = "gateway-service-irsa"
  })
}

# Bedrock invoke permissions for the gateway service
# Issue #133: SECURITY FIX - Scoped Resource ARNs instead of "*"
# Previously used Resource = "*" which is overly permissive
# Now scoped to specific model patterns and this account's resources
resource "aws_iam_role_policy" "gateway_bedrock_invoke" {
  name = "${var.name_prefix}-policy-gateway-bedrock"
  role = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "BedrockInvokeModels"
        Effect = "Allow"
        Action = [
          "bedrock:InvokeModel",
          "bedrock:InvokeModelWithResponseStream"
        ]
        # Issue #133: Scoped to specific model families and inference profiles
        # Using wildcards for model versions but restricted to allowed providers
        Resource = [
          # Anthropic Claude models
          "arn:aws:bedrock:*::foundation-model/anthropic.claude-*",
          # Amazon Titan models
          "arn:aws:bedrock:*::foundation-model/amazon.titan-*",
          # Amazon Nova models
          "arn:aws:bedrock:*::foundation-model/amazon.nova-*",
          # AI21 models (if needed)
          "arn:aws:bedrock:*::foundation-model/ai21.*",
          # Cohere models (if needed)
          "arn:aws:bedrock:*::foundation-model/cohere.*",
          # Meta Llama models
          "arn:aws:bedrock:*::foundation-model/meta.llama*",
          # Mistral models
          "arn:aws:bedrock:*::foundation-model/mistral.*",
          # Cross-region inference profiles (scoped to this account)
          "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/*"
        ]
      },
      {
        Sid    = "BedrockListModels"
        Effect = "Allow"
        Action = [
          "bedrock:ListFoundationModels",
          "bedrock:ListInferenceProfiles",
          "bedrock:GetInferenceProfile"
        ]
        # List operations need * but are read-only
        Resource = "*"
      }
    ]
  })
}

# STS permissions for cross-account pool access + assuming user-connected AWS roles.
# Issue #562: users connect their AWS account by creating a role named
# ADP-Agent-<nickname> in their account; the gateway then calls AssumeRole +
# TagSession to get short-lived credentials for that user's workloads.
resource "aws_iam_role_policy" "gateway_sts" {
  name = "${var.name_prefix}-policy-gateway-sts"
  role = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = ["sts:GetCallerIdentity"]
        Resource = "*"
      }
      ], length(var.gateway_customer_role_arns) == 0 ? [] : [
      {
        Sid      = "AssumeUserConnectedAwsRoles"
        Effect   = "Allow"
        Action   = ["sts:AssumeRole", "sts:TagSession"]
        Resource = sort(tolist(var.gateway_customer_role_arns))
      }
    ])
  })

  lifecycle {
    precondition {
      condition     = alltrue([for arn in var.gateway_customer_role_arns : split(":", arn)[4] != data.aws_caller_identity.current.account_id])
      error_message = "Platform-account roles cannot be approved as personal customer connections."
    }
  }
}

# CloudWatch Logs permissions for the gateway service
resource "aws_iam_role_policy" "gateway_logs" {
  name = "${var.name_prefix}-policy-gateway-irsa-logs"
  role = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup",
          "logs:CreateLogStream",
          "logs:PutLogEvents",
          "logs:DescribeLogStreams"
        ]
        Resource = "arn:aws:logs:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:log-group:/aws/eks/*"
      }
    ]
  })
}

# SSM Parameter read access for the gateway IRSA role (Issue #2944)
# register_app_start (modules/gateway/src/admin/connections/service.py) reads two
# deploy-time SSM parameters at request time:
#   /adp/<env>/webhook-ingress/endpoint   → webhook URL for the App manifest
#   /adp/<env>/gateway/apigw-invoke-url   → broker OAuth callback base URL
# Without ssm:GetParameter the reads raise AccessDeniedException, webhook_url is
# blanked, and the #2674 fail-fast guard returns HTTP 422 "Webhook endpoint not
# configured" (surfaced in the UI as "Failed to start registration"). Scoped
# read-only to this account's /adp/<env>/* prefix, which covers both params and
# any future deploy params the gateway reads. This is the Terraform owner of the
# live inline policy adp-<env>-policy-gateway-ssm-read.
resource "aws_iam_role_policy" "gateway_ssm_read" {
  name = "${var.name_prefix}-policy-gateway-ssm-read"
  role = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "GatewayReadDeployParams"
        Effect = "Allow"
        Action = [
          "ssm:GetParameter",
          "ssm:GetParameters"
        ]
        Resource = "arn:aws:ssm:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:parameter/adp/${var.environment}/*"
      }
    ]
  })
}

# RDS IAM Authentication for the gateway IRSA role
resource "aws_iam_role_policy" "gateway_rds_iam_auth" {
  count = var.enable_rds_iam_auth ? 1 : 0
  name  = "${var.name_prefix}-policy-gateway-rds-iam-auth"
  role  = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["rds-db:connect"]
        Resource = "arn:aws:rds-db:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:dbuser:*/${var.rds_db_username}"
      }
    ]
  })
}

# ElastiCache IAM Authentication for the gateway IRSA role
resource "aws_iam_role_policy" "gateway_elasticache_iam_auth" {
  count = var.enable_elasticache_iam_auth && var.redis_replication_group_id != "" && var.redis_iam_user_id != "" ? 1 : 0
  name  = "${var.name_prefix}-policy-gateway-elasticache-iam-auth"
  role  = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["elasticache:Connect"]
        Resource = [
          "arn:aws:elasticache:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:replicationgroup:${var.redis_replication_group_id}",
          "arn:aws:elasticache:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:user:${var.redis_iam_user_id}"
        ]
      }
    ]
  })
}

# Cross-account Bedrock pool assume role (if pool accounts configured)
resource "aws_iam_role_policy" "gateway_cross_account" {
  count = length(var.pool_account_arns) > 0 ? 1 : 0
  name  = "${var.name_prefix}-policy-gateway-cross-account"
  role  = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["sts:AssumeRole"]
        Resource = [for acct in var.pool_account_arns : "arn:aws:iam::${acct}:role/*BedrockGateway-Pool*"]
      }
    ]
  })
}

# DynamoDB access for agent client lookups (pre-token-generation context)
resource "aws_iam_role_policy" "gateway_dynamodb" {
  name = "${var.name_prefix}-policy-gateway-dynamodb"
  role = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:Scan", "dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource = [
          "arn:aws:dynamodb:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:table/bedrockgw-*",
          "arn:aws:dynamodb:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:table/bedrockgw-*/*"
        ]
      }
    ]
  })
}

# Cognito read permissions for Cognito-backed entity list endpoints
# Issue #226: Cognito as single source of truth for users/teams/orgs
resource "aws_iam_role_policy" "gateway_cognito_read" {
  count = var.cognito_user_pool_id != "" ? 1 : 0
  name  = "${var.name_prefix}-policy-gateway-cognito-read"
  role  = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "CognitoReadUsers"
        Effect = "Allow"
        Action = [
          "cognito-idp:ListUsers",
          "cognito-idp:ListGroups",
          "cognito-idp:ListUsersInGroup",
          "cognito-idp:AdminGetUser"
        ]
        # Scoped to specific user pool if provided, otherwise any pool in this account
        Resource = var.cognito_user_pool_id != "" ? "arn:aws:cognito-idp:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:userpool/${var.cognito_user_pool_id}" : "arn:aws:cognito-idp:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:userpool/*"
      }
    ]
  })
}

# S3 chat logs write permissions for the gateway IRSA role
# Issue #143: Chat logging writes conversation logs to S3
resource "aws_iam_role_policy" "gateway_chat_logs_s3" {
  count = var.chat_logs_bucket_arn != "" ? 1 : 0
  name  = "${var.name_prefix}-policy-gateway-chat-logs-s3"
  role  = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ChatLogsS3Write"
        Effect = "Allow"
        Action = [
          "s3:PutObject"
        ]
        Resource = "${var.chat_logs_bucket_arn}/*"
      },
      {
        Sid    = "ChatLogsS3BucketAccess"
        Effect = "Allow"
        Action = [
          "s3:GetBucketLocation"
        ]
        Resource = var.chat_logs_bucket_arn
      }
    ]
  })
}

# Comprehend PII detection permissions for the gateway IRSA role
# Issue #143: Standard scrub level uses Comprehend to detect PII entities
resource "aws_iam_role_policy" "gateway_comprehend_pii" {
  count = var.enable_comprehend_pii ? 1 : 0
  name  = "${var.name_prefix}-policy-gateway-comprehend-pii"
  role  = aws_iam_role.gateway_service_irsa.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ComprehendPiiDetection"
        Effect = "Allow"
        Action = [
          "comprehend:DetectPiiEntities"
        ]
        Resource = "*"
      }
    ]
  })
}

# Kubernetes Service Account for Gateway Service — annotated with IRSA role
resource "kubernetes_service_account" "gateway_service" {
  metadata {
    name      = "gateway-service"
    namespace = "bedrockgw"
    annotations = {
      "eks.amazonaws.com/role-arn" = aws_iam_role.gateway_service_irsa.arn
    }
  }

  depends_on = [
    aws_eks_cluster.main,
    kubernetes_namespace.bedrockgw
  ]
}

# =============================================================================
# EKS Pod Identity for the gateway service account (#5051)
# =============================================================================
# The gateway brokers tenant workspace-role assumes. Its own credentials must
# come from the platform, not from a stored access key — a long-lived key kept as
# a fallback leaves the credential this design removes still reachable, which
# makes the improvement cosmetic.
#
# Pod identity is the newer of the two keyless mechanisms. Where IRSA projects an
# OIDC token into the pod and the SDK exchanges it via AssumeRoleWithWebIdentity,
# pod identity has the node's agent call the EKS Auth API on the pod's behalf and
# hand back credentials. The practical difference here: the association is an AWS
# resource, so which service account may assume which role is declared in
# Terraform rather than encoded in the role's trust-policy `sub` condition, and no
# annotation on the service account is required.
#
# No `eks-pod-identity-agent` addon is declared. On EKS Auto Mode — which this
# cluster uses (`compute_config.enabled = true` above) — the agent is built in;
# adding the addon would fail or conflict. The node role already carries
# AmazonEKSWorkerNodePolicy (platform/infra/modules/iam/main.tf), which grants the
# eks-auth:AssumeRoleForPodIdentity the agent needs.
#
# Default-off: enabling declares associations but does not switch an existing
# IRSA pod. The SDK checks web-identity credentials before container credentials.
# A deliberate cutover also removes the IRSA annotation/injected web-identity
# environment and rolls the pods; both trust paths remain available. Rollback
# restores the IRSA annotation and rolls pods before removing associations, so a
# running container-credential pod is never left without its delivery mechanism.
# No credential cutover or static-key fallback is performed by this module.
#
# Two associations because the gateway runs in one of two namespaces depending on
# how it was deployed (#33): "bedrockgw" when Terraform created it, "adp-gateway"
# when the deploy workflow did. The IRSA trust policy already accepts both; these
# match it. An association for a namespace/service-account that does not exist is
# inert — it resolves nothing until a pod with that identity runs — so covering
# both is not a grant to anything extra.
resource "aws_eks_pod_identity_association" "gateway_service" {
  for_each = var.enable_gateway_pod_identity ? toset(["bedrockgw", "adp-gateway"]) : toset([])

  cluster_name    = aws_eks_cluster.main.name
  namespace       = each.key
  service_account = "gateway-service"
  role_arn        = aws_iam_role.gateway_service_irsa.arn

  tags = merge(var.common_tags, {
    Name    = "${var.name_prefix}-pod-identity-gateway-${each.key}"
    Service = "eks"
    Purpose = "gateway-pod-identity"
  })

  depends_on = [
    aws_eks_cluster.main,
    aws_iam_role.gateway_service_irsa,
  ]
}

# Security group rules for cluster communication
resource "aws_security_group_rule" "cluster_ingress_node_https" {
  description              = "Allow pods to communicate with the cluster API Server"
  from_port                = 443
  protocol                 = "tcp"
  security_group_id        = aws_eks_cluster.main.vpc_config[0].cluster_security_group_id
  source_security_group_id = var.eks_security_group_id
  to_port                  = 443
  type                     = "ingress"
}

# =============================================================================
# Container Insights (CloudWatch Observability Addon)
# =============================================================================
# Deploys the CloudWatch agent + Fluent Bit to ship pod application logs
# and Container Insights metrics to CloudWatch. This gives us:
# - Pod logs in CloudWatch Logs Insights (including gateway timing breakdowns)
# - Container-level CPU/memory/network metrics
# - Application-level structured log queries

# IAM role for the CloudWatch Observability addon (IRSA)
resource "aws_iam_role" "cloudwatch_observability" {
  permissions_boundary = var.automation_permissions_boundary_arn
  count                = var.enable_container_insights ? 1 : 0
  name                 = "${var.name_prefix}-role-cw-observability"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Federated = aws_iam_openid_connect_provider.cluster.arn
        }
        Action = "sts:AssumeRoleWithWebIdentity"
        Condition = {
          StringEquals = {
            "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
            "${local.oidc_issuer}:sub" = "system:serviceaccount:amazon-cloudwatch:cloudwatch-agent"
          }
        }
      }
    ]
  })

  tags = merge(var.common_tags, {
    Name    = "${var.name_prefix}-role-cw-observability"
    Service = "iam"
    Purpose = "cloudwatch-observability-addon"
  })
}

resource "aws_iam_role_policy_attachment" "cloudwatch_observability" {
  count      = var.enable_container_insights ? 1 : 0
  policy_arn = "arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy"
  role       = aws_iam_role.cloudwatch_observability[0].name
}

resource "aws_eks_addon" "cloudwatch_observability" {
  count         = var.enable_container_insights ? 1 : 0
  cluster_name  = aws_eks_cluster.main.name
  addon_name    = "amazon-cloudwatch-observability"
  addon_version = "v6.7.0-eksbuild.1"

  service_account_role_arn = aws_iam_role.cloudwatch_observability[0].arn

  resolve_conflicts_on_create = "NONE"
  resolve_conflicts_on_update = "PRESERVE"

  lifecycle {
    ignore_changes = [configuration_values]
  }

  depends_on = [
    aws_eks_cluster.main,
    aws_iam_role.cloudwatch_observability,
  ]

  tags = merge(var.common_tags, {
    Name    = "${var.name_prefix}-addon-cw-observability"
    Service = "cloudwatch"
    Purpose = "container-insights"
  })
}

# Metrics API for HPA (issue: gateway had no pod autoscaling).
# EKS Auto Mode scales nodes, not pods — pod scale-out needs an HPA
# (modules/gateway/k8s/hpa.yaml), and an HPA needs the Metrics API, which
# Auto Mode does NOT bundle. This is the managed community addon; it runs
# in-cluster and needs no IAM role.
#
# NOTE: first installed out-of-band via `aws eks create-addon` on 2026-08-30
# to unblock the gateway HPA; resolve_conflicts_on_create = "OVERWRITE"
# adopts that existing install on the next platform apply instead of erroring.
resource "aws_eks_addon" "metrics_server" {
  cluster_name = aws_eks_cluster.main.name
  addon_name   = "metrics-server"
  # Verified EKS 1.35 security rebuild; keep a reviewed version on future applies.
  addon_version = "v0.9.0-eksbuild.11"

  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"

  depends_on = [aws_eks_cluster.main]

  tags = merge(var.common_tags, {
    Name    = "${var.name_prefix}-addon-metrics-server"
    Service = "eks"
    Purpose = "metrics-api-for-hpa"
  })
}

# =============================================================================
# NetworkPolicy enforcement — EKS Auto Mode network-policy controller (#4999)
# =============================================================================
# A Kubernetes NetworkPolicy is only a declaration. Something has to translate
# it into per-pod enforcement and program the dataplane. Auto Mode ships that
# controller but leaves it OFF, and nothing in this repo asked for it — so every
# NetworkPolicy we have ever written has been decorative.
#
# That is not a theoretical gap. Evaluation #3967 (check W1-04) applied a plain
# deny-all ingress policy to a probe pod, with labels confirmed matching the
# podSelector, and a non-gateway caller still got HTTP 200. The namespace's
# `default-deny-egress` and `agent-scaledjob-egress` policies had been in place
# for months and were equally unenforced, so the worker egress restriction that
# operators and prior security reviews believed was protecting the sandbox was
# not restricting anything.
#
# Enablement is a ConfigMap, not an addon. On Auto Mode there is no managed
# `vpc-cni` addon and no `aws-node` DaemonSet to configure — AWS documents this
# single key instead:
#   https://docs.aws.amazon.com/eks/latest/userguide/auto-net-pol.html
# Note what is deliberately NOT touched here: `compute_config` above, and the
# default NodeClass. The NodeClass already reports `networkPolicy: DefaultAllow`
# — that is the mode, not a disablement, so mutating it would be a cluster-wide
# networking change with no bearing on this gap (#4999 non-goals).
#
# `kubernetes_config_map` (create) rather than `kubernetes_config_map_v1_data`
# (patch) because on an Auto Mode cluster this ConfigMap does not exist at all —
# confirmed absent on adp-dev-eks-cluster (`NotFound`). If a future environment
# has it pre-created out-of-band, this resource will fail loudly on
# "already exists" rather than silently diverge; import it or switch that
# environment to the patch resource. A loud failure is the intended behaviour.
#
# Default-off (see variables.tf). Enabling it is the moment four existing
# policies begin to bite at once, so it must be a deliberate per-environment
# decision — and it must land AFTER the ADOT collector egress policy in
# modules/agent-factory/webhook-ingress/infra/scaledjob-netpol.tf, or agent
# telemetry stops with no error anywhere. Rollback is this variable back to
# false plus an apply; enforcement stops and today's behaviour returns.
resource "kubernetes_config_map" "amazon_vpc_cni" {
  count = var.enable_network_policy_controller ? 1 : 0

  metadata {
    name      = "amazon-vpc-cni"
    namespace = "kube-system"
  }

  data = {
    "enable-network-policy-controller" = "true"
  }

  depends_on = [
    aws_eks_cluster.main,
    time_sleep.wait_for_access_entry,
  ]
}

# CI runner EKS access is managed in the workflow pre-apply step
# to avoid chicken-and-egg: runner needs access to run Terraform,
# but Terraform would create the access entry
