variable "enable_smart_endpoint_deployment" {
  type    = bool
  default = false
}

variable "smart_endpoint_rds_username" {
  type    = string
  default = ""
  validation {
    condition     = var.smart_endpoint_rds_username == "" || can(regex("^[a-zA-Z_][a-zA-Z0-9_]*$", var.smart_endpoint_rds_username))
    error_message = "Use the exact existing gateway database IAM username."
  }
}

locals {
  smart_endpoint_account = data.aws_caller_identity.current.account_id
  smart_endpoint_prefix  = "adp-${var.environment}-smart-endpoint"
  smart_endpoint_project = "arn:aws:codebuild:${var.aws_region}:${local.smart_endpoint_account}:project/${local.smart_endpoint_prefix}-image-build"
  smart_endpoint_log     = "arn:aws:logs:${var.aws_region}:${local.smart_endpoint_account}:log-group:/aws/codebuild/${local.smart_endpoint_prefix}-image-build"
  smart_endpoint_bucket  = "arn:aws:s3:::adp-terraform-state-${local.smart_endpoint_account}"
  smart_endpoint_state   = "${var.environment}/modules/smart-gateway-endpoint/terraform.tfstate"
  smart_endpoint_source  = "${local.smart_endpoint_bucket}/codebuild/src/${local.smart_endpoint_prefix}-image-build/*"
  smart_endpoint_repos = [for name in ["smart-gateway-von", "smart-endpoint-reconciler"] :
    "arn:aws:ecr:${var.aws_region}:${local.smart_endpoint_account}:repository/${name}"
  ]
  smart_endpoint_roles = {
    reconciler  = "arn:aws:iam::${local.smart_endpoint_account}:role/${local.smart_endpoint_prefix}-reconciler"
    image_build = "arn:aws:iam::${local.smart_endpoint_account}:role/${local.smart_endpoint_prefix}-image-build"
  }
  smart_endpoint_ecr_publish = [
    "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload",
    "ecr:DescribeImages", "ecr:GetDownloadUrlForLayer", "ecr:InitiateLayerUpload",
    "ecr:PutImage", "ecr:UploadLayerPart"
  ]
  smart_endpoint_workload_statements = {
    reconciler = [{ Effect = "Allow", Action = ["rds-db:connect"], Resource = "arn:aws:rds-db:${var.aws_region}:${local.smart_endpoint_account}:dbuser:*/${var.smart_endpoint_rds_username}" }]
    image_build = [
      { Effect = "Allow", Action = ["s3:GetObject", "s3:GetObjectVersion"], Resource = local.smart_endpoint_source },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${local.smart_endpoint_log}:*" },
      { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = "*" },
      { Effect = "Allow", Action = local.smart_endpoint_ecr_publish, Resource = local.smart_endpoint_repos },
    ]
  }
  smart_endpoint_deployment_statements = concat([
    { Sid = "Cluster", Effect = "Allow", Action = ["eks:DescribeCluster"], Resource = "arn:aws:eks:${var.aws_region}:${local.smart_endpoint_account}:cluster/${var.cluster_name}" },
    { Sid = "StateBucket", Effect = "Allow", Action = ["s3:ListBucket", "s3:GetBucketLocation"], Resource = local.smart_endpoint_bucket },
    { Sid = "PlatformInputs", Effect = "Allow", Action = ["s3:GetObject"], Resource = "${local.smart_endpoint_bucket}/${var.environment}/platform/terraform.tfstate" },
    { Sid = "EndpointState", Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${local.smart_endpoint_bucket}/${local.smart_endpoint_state}" },
    { Sid = "BuildSource", Effect = "Allow", Action = ["s3:PutObject"], Resource = local.smart_endpoint_source },
    { Sid = "LockTable", Effect = "Allow", Action = ["dynamodb:DescribeTable"], Resource = "arn:aws:dynamodb:${var.aws_region}:${local.smart_endpoint_account}:table/adp-terraform-locks" },
    { Sid = "EndpointLock", Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"], Resource = "arn:aws:dynamodb:${var.aws_region}:${local.smart_endpoint_account}:table/adp-terraform-locks", Condition = {
      "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = [
        "adp-terraform-state-${local.smart_endpoint_account}/${local.smart_endpoint_state}",
        "adp-terraform-state-${local.smart_endpoint_account}/${local.smart_endpoint_state}-md5"
      ] }, Null = { "dynamodb:LeadingKeys" = "false" }
    } },
    { Sid = "Repositories", Effect = "Allow", Action = [
      "ecr:CreateRepository", "ecr:DescribeRepositories", "ecr:ListTagsForResource", "ecr:TagResource", "ecr:UntagResource",
      "ecr:PutImageScanningConfiguration", "ecr:PutImageTagMutability", "ecr:GetLifecyclePolicy", "ecr:PutLifecyclePolicy", "ecr:DescribeImages"
    ], Resource = local.smart_endpoint_repos },
    { Sid = "ImageBuild", Effect = "Allow", Action = ["codebuild:CreateProject", "codebuild:UpdateProject", "codebuild:BatchGetProjects", "codebuild:StartBuild", "codebuild:BatchGetBuilds"], Resource = local.smart_endpoint_project },
    { Sid = "LogDiscovery", Effect = "Allow", Action = ["logs:DescribeLogGroups"], Resource = "*" },
    { Sid = "BuildLogs", Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:PutRetentionPolicy", "logs:ListTagsForResource", "logs:TagResource", "logs:UntagResource"], Resource = [local.smart_endpoint_log, "${local.smart_endpoint_log}:*"] },
    { Sid = "ReadWorkloadRoles", Effect = "Allow", Action = ["iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies", "iam:ListInstanceProfilesForRole", "iam:ListRoleTags"], Resource = values(local.smart_endpoint_roles) },
    { Sid = "ConfigureWorkloadRoles", Effect = "Allow", Action = ["iam:UpdateAssumeRolePolicy", "iam:UpdateRole", "iam:PutRolePolicy", "iam:TagRole", "iam:UntagRole"], Resource = values(local.smart_endpoint_roles) },
    { Sid = "PassBuildRole", Effect = "Allow", Action = ["iam:PassRole"], Resource = local.smart_endpoint_roles.image_build, Condition = { StringEquals = { "iam:PassedToService" = "codebuild.amazonaws.com" } } },
    ], [for name, arn in local.smart_endpoint_roles : {
      Sid       = "BoundedRole${replace(name, "_", "")}", Effect = "Allow", Action = ["iam:CreateRole", "iam:PutRolePermissionsBoundary"], Resource = arn,
      Condition = { ArnEquals = { "iam:PermissionsBoundary" = "arn:aws:iam::${local.smart_endpoint_account}:policy/${local.smart_endpoint_prefix}-${name}-ceiling" } }
    }]
  )
}

resource "aws_iam_policy" "smart_endpoint_workload_ceiling" {
  for_each = var.enable_smart_endpoint_deployment ? toset(keys(local.smart_endpoint_workload_statements)) : toset([])
  name     = "${local.smart_endpoint_prefix}-${each.key}-ceiling"
  policy   = jsonencode({ Version = "2012-10-17", Statement = local.smart_endpoint_workload_statements[each.key] })
  lifecycle {
    precondition {
      condition     = var.smart_endpoint_rds_username != ""
      error_message = "Smart Endpoint requires the existing gateway database IAM username."
    }
  }
}

resource "aws_iam_policy" "smart_endpoint_deployment_ceiling" {
  count  = var.enable_smart_endpoint_deployment ? 1 : 0
  name   = "${local.smart_endpoint_prefix}-deployment-ceiling"
  policy = jsonencode({ Version = "2012-10-17", Statement = local.smart_endpoint_deployment_statements })
  lifecycle {
    precondition {
      condition     = length(jsonencode({ Version = "2012-10-17", Statement = local.smart_endpoint_deployment_statements })) <= 6144
      error_message = "Smart Endpoint deployment ceiling exceeds the IAM policy quota."
    }
  }
}

resource "aws_iam_role" "smart_endpoint_deployment" {
  count                = var.enable_smart_endpoint_deployment ? 1 : 0
  name                 = "${local.smart_endpoint_prefix}-trusted-deployment"
  max_session_duration = 10800
  permissions_boundary = aws_iam_policy.smart_endpoint_deployment_ceiling[0].arn
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Allow", Action = "sts:AssumeRoleWithWebIdentity",
    Principal = { Federated = data.aws_iam_openid_connect_provider.github.arn },
    Condition = { StringEquals = {
      "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com",
      "token.actions.githubusercontent.com:sub" = "repo:${var.repository}:environment:adp-smart-endpoint-deploy-${var.environment}"
    } }
  }] })
  depends_on = [aws_iam_policy.smart_endpoint_workload_ceiling]
}

resource "aws_iam_role_policy_attachment" "smart_endpoint_deployment" {
  count      = var.enable_smart_endpoint_deployment ? 1 : 0
  role       = aws_iam_role.smart_endpoint_deployment[0].name
  policy_arn = aws_iam_policy.smart_endpoint_deployment_ceiling[0].arn
}

resource "aws_eks_access_entry" "smart_endpoint_deployment" {
  count             = var.enable_smart_endpoint_deployment ? 1 : 0
  cluster_name      = var.cluster_name
  principal_arn     = aws_iam_role.smart_endpoint_deployment[0].arn
  kubernetes_groups = ["adp:smart-endpoint-release"]
  type              = "STANDARD"
}

output "smart_endpoint_deployment_role_arn" {
  value = var.enable_smart_endpoint_deployment ? aws_iam_role.smart_endpoint_deployment[0].arn : null
}
