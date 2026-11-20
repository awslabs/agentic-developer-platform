# =============================================================================
# ADP Platform Infrastructure
# =============================================================================
# Shared infrastructure used by all ADP modules:
# - VPC and networking
# - EKS cluster
# - ECR container registry
# - Base IAM roles
# =============================================================================

terraform {
  required_version = ">= 1.5"

  backend "s3" {
    # Configured via backend.tfvars
  }

  required_providers {
    # AWS >= 6.42.0 is a state-decoding floor, not a feature preference (#5831).
    #
    # `~> 5.0` resolves to 5.100.0, the final 5.x release. Provider 5.x publishes
    # no *resource identity* schema for aws_eks_addon, so once the live state
    # record carries the identity fields a newer provider writes
    # (account_id, addon_name, cluster_name, region), Terraform can still plan
    # but can no longer serialise that state to JSON:
    #
    #   Failed to marshal plan to json: error marshaling prior state:
    #   no resource identity schema found for aws_eks_addon.coredns
    #
    # That breaks `terraform show -json <saved-plan>`, which is how a saved plan
    # is inspected before apply — so the constraint, not the plan, was blocking
    # scoped-plan review. Note a plain `terraform plan` still reports "no
    # changes" here, which is why this surfaced only at the JSON-export step.
    #
    # 6.42.0 specifically: that release added aws_eks_addon `namespace_config`,
    # a field already present in the dev state record. Verified empirically with
    # Terraform 1.14.9 against a representative newer-provider state —
    # 6.41.0 still fails with the message above; 6.42.0 decodes and exports.
    # Do not lower this floor below 6.42.0.
    aws = {
      source = "hashicorp/aws"
      # Keep the full install on its qualified provider. 6.69.0 breaks inline
      # Lambda uploads (hashicorp/terraform-provider-aws#50474).
      version = "6.68.0"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.23"
    }
    tls = {
      source  = "hashicorp/tls"
      version = "~> 4.0"
    }
    time = {
      source  = "hashicorp/time"
      version = "~> 0.9"
    }
  }
}

data "aws_caller_identity" "current" {}

# Issue #2563: Check whether the CI runner role exists before referencing it in
# EKS access entries. On a fresh-account first deploy, this role is created by
# agent-factory/runner-iam (a later phase) and doesn't exist yet. The data
# source returns an empty arns list (no error) when no matching role is found,
# letting us conditionally exclude it from cluster_admin_principal_arns.
data "aws_iam_roles" "ci_runner" {
  name_regex  = "^${local.name_prefix}-agent-runner-role$"
  path_prefix = "/"
}

# Issue #4027: Resolve the deployer's real IAM role ARN instead of reconstructing
# it from the STS assumed-role ARN. STS ARNs never carry the IAM path, so the old
# string rewrite (`assumed-role/NAME/session` → `role/NAME`) produced a
# nonexistent principal for AWS IAM Identity Center permission-set roles, which
# live under /aws-reserved/sso.amazonaws.com/<region>/ — and
# aws_eks_access_entry fails with InvalidParameterException "invalid principal"
# on a principal that doesn't exist. GetRole's RoleName pattern ([\w+=,.@-]+)
# can't contain "/", so lookup is by friendly name only; the returned arn is
# path-qualified. Note EKS access entries *accept* an IAM path (unlike aws-auth
# ConfigMap entries, which forbid it) — so the path must be preserved, not
# stripped.
#
# count-guarded because this singular data source hard-errors at plan time when
# the role isn't found, unlike the plural data.aws_iam_roles.ci_runner above
# (which returns an empty list — exactly the tolerance #2563 relies on). Here
# absence *should* be loud, but only for assumed-role callers: a plain IAM user
# caller has no role to look up and must not fail the plan.
data "aws_iam_role" "deployer" {
  count = length(regexall("^arn:[^:]+:sts::[0-9]+:assumed-role/", local.caller_arn)) > 0 ? 1 : 0

  name = regex("^arn:[^:]+:sts::[0-9]+:assumed-role/([^/]+)/", local.caller_arn)[0]
}

locals {
  name_prefix  = coalesce(var.name_prefix, "adp-${var.environment}")
  state_bucket = coalesce(var.state_bucket, "adp-terraform-state-${data.aws_caller_identity.current.account_id}")
  common_tags = {
    Project     = "adp"
    Environment = var.environment
    Module      = "platform"
    ManagedBy   = "terraform"
    Owner       = "platform-team"
    CostCenter  = "engineering"
  }

  # Deployer principal that should get EKS cluster-admin.
  # If the caller is an assumed role (e.g. arn:aws:sts::<acct>:assumed-role/Admin/session),
  # resolve the underlying IAM role ARN so the access entry is stable. See the
  # data.aws_iam_role.deployer comment above for why this is a lookup, not a
  # string rewrite (issue #4027). Non-assumed-role callers (plain IAM users)
  # pass through unchanged — the data source isn't created for them, so the [0]
  # index is only ever evaluated on the assumed-role branch.
  caller_arn = data.aws_caller_identity.current.arn
  deployer_role_arn = (
    length(data.aws_iam_role.deployer) > 0
    ? data.aws_iam_role.deployer[0].arn
    : local.caller_arn
  )

  # CI/ARC runner role — always granted cluster-admin so a human-run apply
  # never destroys the runner's access entry (and vice-versa). Derived from
  # name_prefix + account, so it's portable across environments. Without this,
  # the admin set was just the deploying caller: a CI apply (as the runner)
  # would drop the human Admin entry and a human apply (as Admin) would drop
  # the runner entry — a flip-flop that tripped the destroy-safety gate every
  # apply. The other human operator role(s) go in extra_cluster_admin_principal_arns.
  #
  # Issue #2563: On a fresh-account first deploy, this role doesn't exist yet
  # (created later by agent-factory/runner-iam). We conditionally include it
  # using a data lookup so that aws_eks_access_entry doesn't fail with
  # InvalidParameterException when the principal doesn't exist.
  ci_runner_role_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.name_prefix}-agent-runner-role"

  # Downstream patch T5: when manage_ci_runner_cluster_admin is false the runner is
  # excluded however it arrives — filtering the concat alone is not enough, because
  # on a CI-run apply the runner *is* the deployer. Without this, platform and
  # agent-factory each revert the other's view of the same access entry and the two
  # states fight indefinitely.
  cluster_admin_principal_arns = [
    for arn in distinct(concat(
      [local.deployer_role_arn],
      var.manage_ci_runner_cluster_admin && length(data.aws_iam_roles.ci_runner.arns) > 0 ? [local.ci_runner_role_arn] : [],
      var.extra_cluster_admin_principal_arns,
    )) : arn
    # The release deployer's entry is owned by platform/release-infra. Avoid
    # attempting to create the same EKS entry when that role runs an upgrade.
    if(var.manage_ci_runner_cluster_admin || arn != local.ci_runner_role_arn) &&
    arn != "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/adp-release-deploy" &&
    arn != "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.name_prefix}-trusted-deployment" &&
    arn != "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.name_prefix}-agent-authority-worker-role" &&
    (!var.agent_legacy_worker_admin_retired || arn != "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${local.name_prefix}-agent-scaledjob-role")
  ]
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = local.common_tags
  }
}

# Configure the kubernetes provider against the cluster created below.
# On the first apply the cluster doesn't exist yet — the provider only evaluates
# on resources that reference it, and those resources have depends_on set.
provider "kubernetes" {
  host                   = module.eks.cluster_endpoint
  cluster_ca_certificate = base64decode(module.eks.cluster_ca_certificate)

  exec {
    api_version = "client.authentication.k8s.io/v1beta1"
    command     = "aws"
    args        = ["eks", "get-token", "--cluster-name", module.eks.cluster_name, "--region", var.aws_region]
  }
}

# -----------------------------------------------------------------------------
# Networking
# -----------------------------------------------------------------------------
module "networking" {
  source = "./modules/networking"

  environment = var.environment
  aws_region  = var.aws_region
  name_prefix = local.name_prefix
  common_tags = local.common_tags

  vpc_cidr             = var.vpc_cidr
  az_count             = var.az_count
  single_nat_gateway   = var.single_nat_gateway
  private_subnet_cidrs = var.private_subnet_cidrs
}

# -----------------------------------------------------------------------------
# Base IAM Roles (cluster + node group service roles)
# -----------------------------------------------------------------------------
module "iam" {
  automation_permissions_boundary_arn = var.automation_permissions_boundary_arn
  source                              = "./modules/iam"

  environment             = var.environment
  name_prefix             = local.name_prefix
  common_tags             = local.common_tags
  cluster_name            = "${local.name_prefix}-eks-cluster"
  create_instance_profile = var.create_instance_profile

  # Leave downstream feature flags at defaults (disabled) — this platform layer
  # only provisions the *baseline* roles. Feature-specific policies (RDS IAM,
  # chat logging, etc.) are added by the modules that turn them on.
  enable_rds_iam_auth         = false
  enable_elasticache_iam_auth = false
  enable_chat_logging         = false
  enable_comprehend_pii       = false
  enable_xray_tracing         = false
}

# -----------------------------------------------------------------------------
# EKS Cluster (Auto Mode)
# -----------------------------------------------------------------------------
module "eks" {
  tools_agentcore_gateway_arn         = var.tools_agentcore_gateway_arn
  tools_internal_authorize_api_arn    = var.tools_internal_authorize_api_arn
  tools_execution_table_arn           = var.tools_execution_table_arn
  gateway_customer_role_arns          = var.gateway_customer_role_arns
  automation_permissions_boundary_arn = var.automation_permissions_boundary_arn
  source                              = "./modules/eks"

  environment = var.environment
  name_prefix = local.name_prefix
  common_tags = local.common_tags

  vpc_id                = module.networking.vpc_id
  private_subnet_ids    = module.networking.private_subnet_ids
  eks_security_group_id = module.networking.eks_security_group_id

  # Reviewed additional EXISTING private capacity subnets for the cluster's own
  # subnet set (#5830). Empty by default — the cluster's subnet set is then
  # exactly module.networking.private_subnet_ids, as before. The AZ list lets the
  # module refuse a subnet in a zone the cluster has no existing capacity in,
  # without an extra API read.
  additional_private_subnet_ids_by_az = var.additional_private_subnet_ids_by_az
  capacity_existing_cluster           = var.capacity_existing_cluster
  private_subnet_availability_zones   = module.networking.private_subnet_availability_zones

  eks_cluster_role_arn         = module.iam.eks_cluster_role_arn
  node_group_role_arn          = module.iam.eks_node_group_role_arn
  eks_public_access_cidrs      = var.eks_public_access_cidrs
  endpoint_public_access       = var.eks_endpoint_public_access
  endpoint_private_access      = var.eks_endpoint_private_access
  cluster_admin_principal_arns = local.cluster_admin_principal_arns

  cluster_version           = var.eks_cluster_version
  node_group_instance_types = var.eks_node_instance_types
  node_group_desired_size   = var.eks_node_desired_size
  node_group_min_size       = var.eks_node_min_size
  node_group_max_size       = var.eks_node_max_size

  enable_container_insights = var.enable_container_insights

  # Issue #4999: NetworkPolicy enforcement. Applying this with the variable true
  # is the point at which every existing NetworkPolicy starts taking effect, so
  # the ADOT collector egress policy (webhook-ingress module) must already be
  # applied — see docs/runbooks/network-policy-enforcement.md.
  enable_network_policy_controller = var.enable_network_policy_controller
}

# -----------------------------------------------------------------------------
# EKS-managed cluster SG → RDS / Redis ingress
# -----------------------------------------------------------------------------
# EKS Auto Mode attaches its own managed cluster SG (cluster.resourcesVpcConfig.
# clusterSecurityGroupId) to every node, not the custom aws_security_group.eks
# in modules/networking. Without these rules, gateway pods can't reach RDS or
# Redis. Declared here (not in modules/networking) because the EKS module must
# exist first so we can read its cluster_security_group_id output.
resource "aws_security_group_rule" "rds_from_eks_cluster" {
  type                     = "ingress"
  description              = "PostgreSQL from EKS-managed cluster SG"
  from_port                = 5432
  to_port                  = 5432
  protocol                 = "tcp"
  security_group_id        = module.networking.rds_security_group_id
  source_security_group_id = module.eks.cluster_security_group_id
}

resource "aws_security_group_rule" "redis_from_eks_cluster" {
  type                     = "ingress"
  description              = "Redis from EKS-managed cluster SG"
  from_port                = 6379
  to_port                  = 6379
  protocol                 = "tcp"
  security_group_id        = module.networking.redis_security_group_id
  source_security_group_id = module.eks.cluster_security_group_id
}

# Interface VPC endpoints (STS, Secrets Manager, ECR, etc.) — HTTPS from the
# EKS-managed cluster SG. Without this, IRSA pods can't reach the regional STS
# endpoint to assume their role: `sts:AssumeRoleWithWebIdentity` hangs, which in
# turn hangs anything that needs AWS creds (RDS IAM-auth token generation, the
# rds-bootstrap job, Secrets Manager reads) and shows up as CrashLoopBackOff
# with the app stuck in startup. The vpc_endpoints SG in modules/networking only
# allows the custom aws_security_group.eks; Auto Mode pods use the managed
# cluster SG instead — same reason the rds/redis rules above exist here.
resource "aws_security_group_rule" "vpc_endpoints_from_eks_cluster" {
  type                     = "ingress"
  description              = "HTTPS to interface VPC endpoints from EKS-managed cluster SG"
  from_port                = 443
  to_port                  = 443
  protocol                 = "tcp"
  security_group_id        = module.networking.vpc_endpoint_sg_id
  source_security_group_id = module.eks.cluster_security_group_id
}

# -----------------------------------------------------------------------------
# ECR Repositories
# -----------------------------------------------------------------------------
module "ecr" {
  source                   = "./modules/ecr"
  manage_registry_scanning = var.manage_ecr_registry_scanning

  environment            = var.environment
  name_prefix            = local.name_prefix
  common_tags            = local.common_tags
  repositories           = var.ecr_repositories
  repository_encryption  = var.ecr_repository_encryption
  cloudwatch_kms_key_arn = aws_kms_key.cloudwatch.arn
}

# -----------------------------------------------------------------------------
# Terraform state bucket: cross-account read/write for Superplane workspace
# provisioning.
#
# superplane-paid-worker runs inside the MANAGEMENT cluster but, for a
# customer-linked AWS account, drives Terraform from a provider role that
# lives IN THE TARGET ACCOUNT (the standard ADP-Agent-<nickname> Quick-Create
# role; see modules/gateway/src/shared/aws_role_trust.py and cfn_template.py).
# That role's own identity policy already grants it s3:ListBucket/GetObject/
# PutObject scoped to its own operation's key
# (modules/domain-apps/superplane/infra/domain-provider/execution-policy.tf),
# but S3 requires BOTH sides to agree for cross-account access: without a
# bucket policy here, every cross-account ADP-Agent-* role gets AccessDenied
# on this bucket no matter what its own policy allows. This bucket was never
# given one (platform/scripts/bootstrap.sh only sets versioning/encryption/
# public-access-block), so the only account that has ever reached workspace
# state here is the platform's own account — the first real cross-account
# workspace surfaced this as a hard failure
# ("Unable to list objects in S3 bucket ... AccessDenied") deep inside
# `terraform init`, with no further detail surfaced by design (see
# modules/domain-apps/superplane/workspace_provisioning/process.py).
#
# Scope: any role matching the ADP-Agent-* naming convention, in any account,
# restricted to the superplane-workspaces state prefix only. The identity-side
# policy is what actually confines a given role to its own org_id/workspace_id
# key; this statement only has to open the door at all.
data "aws_iam_policy_document" "terraform_state_cross_account" {
  statement {
    sid     = "SuperplaneWorkspaceWorkerListState"
    effect  = "Allow"
    actions = ["s3:ListBucket", "s3:ListBucketVersions"]

    principals {
      type        = "AWS"
      identifiers = ["*"]
    }

    resources = ["arn:aws:s3:::${local.state_bucket}"]

    condition {
      test     = "StringLike"
      variable = "aws:PrincipalArn"
      values   = ["arn:aws:iam::*:role/ADP-Agent-*"]
    }

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values = [
        "*/modules/superplane-workspaces/v2/*",
      ]
    }
  }

  statement {
    sid     = "SuperplaneWorkspaceWorkerReadWriteState"
    effect  = "Allow"
    actions = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]

    principals {
      type        = "AWS"
      identifiers = ["*"]
    }

    resources = [
      "arn:aws:s3:::${local.state_bucket}/*/modules/superplane-workspaces/v2/*",
    ]

    condition {
      test     = "StringLike"
      variable = "aws:PrincipalArn"
      values   = ["arn:aws:iam::*:role/ADP-Agent-*"]
    }
  }
}

resource "aws_s3_bucket_policy" "terraform_state_cross_account" {
  bucket = local.state_bucket
  policy = data.aws_iam_policy_document.terraform_state_cross_account.json
}

# -----------------------------------------------------------------------------
# CodeBuild Projects (docker-requiring builds only)
# -----------------------------------------------------------------------------
module "codebuild" {
  source = "./modules/codebuild"

  name_prefix                = local.name_prefix
  state_bucket               = local.state_bucket
  common_tags                = local.common_tags
  security_scans_bucket_arn  = module.security_scans.bucket_arn
  security_scans_bucket_name = module.security_scans.bucket_name
  account_id                 = data.aws_caller_identity.current.account_id
  aws_region                 = var.aws_region
  ecr_registry               = "${data.aws_caller_identity.current.account_id}.dkr.ecr.${var.aws_region}.amazonaws.com"
  enable_gitlab_runner_build = var.enable_gitlab_runner_build
}

# -----------------------------------------------------------------------------
# Security Scans (S3 archival for SARIF results)
# -----------------------------------------------------------------------------
module "security_scans" {
  source = "./modules/security-scans"

  environment = var.environment
  account_id  = data.aws_caller_identity.current.account_id
}
