# Tools platform release identity (#7513): the AgentCore gateway Terraform, the
# tools façade service and the interceptor Lambda, released from the protected
# `adp-tools-deploy-<environment>` GitHub environment. Mirrors the gateway and
# context deployment profiles: one OIDC trust pinned to that environment, an
# explicit action ceiling, exact resource names, and namespaced Kubernetes access.
# Nothing here can touch other roles, other repositories, other functions or
# other Terraform states, and key destruction is denied outright.
variable "enable_tools_deployment" {
  type    = bool
  default = false
}

locals {
  tools_account    = data.aws_caller_identity.current.account_id
  tools_cluster    = "arn:aws:eks:${var.aws_region}:${local.tools_account}:cluster/${var.cluster_name}"
  tools_repository = "arn:aws:ecr:${var.aws_region}:${local.tools_account}:repository/adp-tools-facade"
  tools_state      = "arn:aws:s3:::adp-terraform-state-${local.tools_account}"
  tools_state_keys = "${local.tools_state}/tools/platform/*"
  tools_table      = "arn:aws:dynamodb:${var.aws_region}:${local.tools_account}:table/adp-tools-${var.environment}-executions"
  tools_gateways   = "arn:aws:bedrock-agentcore:${var.aws_region}:${local.tools_account}:gateway/*"
  tools_function   = "arn:aws:lambda:${var.aws_region}:${local.tools_account}:function:adp-tools-${var.environment}-interceptor"
  tools_log_groups = [
    "arn:aws:logs:${var.aws_region}:${local.tools_account}:log-group:/aws/lambda/adp-tools-${var.environment}-*",
    "arn:aws:logs:${var.aws_region}:${local.tools_account}:log-group:/aws/codebuild/adp-tools-${var.environment}-*",
  ]
  tools_build_project = "arn:aws:codebuild:${var.aws_region}:${local.tools_account}:project/adp-tools-${var.environment}-facade-build"
  tools_build_source  = "${local.tools_state}/codebuild/src/adp-tools-${var.environment}-facade-build/*"
  tools_ssm_release   = "arn:aws:ssm:${var.aws_region}:${local.tools_account}:parameter/adp/${var.environment}/tools/*"
  tools_ssm_read = [
    local.tools_ssm_release,
    "arn:aws:ssm:${var.aws_region}:${local.tools_account}:parameter/adp/${var.environment}/gateway/internal-plane-alb-dns",
    "arn:aws:ssm:${var.aws_region}:${local.tools_account}:parameter/adp/${var.environment}/gateway/apigw-invoke-url",
  ]
  # The exact workload roles the tools platform Terraform owns. Anything else is
  # denied below even if a resource policy would allow it.
  tools_roles = [
    "arn:aws:iam::${local.tools_account}:role/adp-tools-${var.environment}-gateway",
    "arn:aws:iam::${local.tools_account}:role/adp-tools-${var.environment}-interceptor",
    "arn:aws:iam::${local.tools_account}:role/adp-${var.environment}-role-tools-facade",
    "arn:aws:iam::${local.tools_account}:role/adp-tools-${var.environment}-facade-build",
  ]
  tools_actions = [
    "sts:GetCallerIdentity", "eks:DescribeCluster",
    "ssm:GetParameter", "ssm:PutParameter",
    "s3:ListBucket", "s3:GetObject", "s3:PutObject", "s3:DeleteObject",
    "ecr:GetAuthorizationToken", "ecr:CreateRepository", "ecr:DescribeRepositories", "ecr:DescribeImages",
    "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability",
    "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage",
    "ecr:GetLifecyclePolicy", "ecr:PutLifecyclePolicy", "ecr:ListTagsForResource", "ecr:TagResource",
    "ecr:PutImageScanningConfiguration", "ecr:PutImageTagMutability",
    "dynamodb:CreateTable", "dynamodb:DescribeTable", "dynamodb:UpdateTable", "dynamodb:DescribeContinuousBackups",
    "dynamodb:UpdateContinuousBackups", "dynamodb:DescribeTimeToLive", "dynamodb:UpdateTimeToLive",
    "dynamodb:ListTagsOfResource", "dynamodb:TagResource", "dynamodb:UntagResource",
    "kms:CreateKey", "kms:DescribeKey", "kms:GetKeyPolicy", "kms:PutKeyPolicy", "kms:GetKeyRotationStatus",
    "kms:EnableKeyRotation", "kms:ListResourceTags", "kms:TagResource", "kms:CreateAlias", "kms:UpdateAlias",
    "kms:DeleteAlias", "kms:ListAliases",
    # DynamoDB and AgentCore encrypt the tools table and gateway with the keys this
    # stack creates; the creating caller must be able to hand them a data key and a
    # grant. Other keys' policies do not admit this role, so the reach stays at the
    # tools keys.
    "kms:GenerateDataKey", "kms:Decrypt", "kms:Encrypt", "kms:CreateGrant", "kms:RetireGrant", "kms:ListGrants",
    "iam:CreateRole", "iam:GetRole", "iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:GetRolePolicy",
    "iam:DeleteRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies", "iam:ListInstanceProfilesForRole",
    "iam:TagRole", "iam:ListRoleTags", "iam:PassRole",
    "bedrock-agentcore:CreateGateway", "bedrock-agentcore:GetGateway", "bedrock-agentcore:UpdateGateway",
    "bedrock-agentcore:ListGateways", "bedrock-agentcore:CreateGatewayTarget", "bedrock-agentcore:GetGatewayTarget",
    "bedrock-agentcore:UpdateGatewayTarget", "bedrock-agentcore:DeleteGatewayTarget", "bedrock-agentcore:ListGatewayTargets",
    "bedrock-agentcore:SynchronizeGatewayTargets", "bedrock-agentcore:PutResourcePolicy", "bedrock-agentcore:GetResourcePolicy",
    "bedrock-agentcore:DeleteResourcePolicy", "bedrock-agentcore:TagResource", "bedrock-agentcore:ListTagsForResource",
    # Creating a gateway makes the service register a workload identity in the
    # account's default directory on the caller's behalf; without these the
    # gateway is created and then settles FAILED.
    "bedrock-agentcore:CreateWorkloadIdentity", "bedrock-agentcore:GetWorkloadIdentity",
    "bedrock-agentcore:UpdateWorkloadIdentity", "bedrock-agentcore:ListWorkloadIdentities",
    "lambda:CreateFunction", "lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:UpdateFunctionConfiguration",
    "lambda:UpdateFunctionCode", "lambda:PublishVersion", "lambda:ListVersionsByFunction", "lambda:GetAlias",
    "lambda:CreateAlias", "lambda:UpdateAlias", "lambda:ListAliases", "lambda:GetPolicy", "lambda:AddPermission",
    "lambda:TagResource", "lambda:ListTags",
    "logs:CreateLogGroup", "logs:DescribeLogGroups", "logs:PutRetentionPolicy", "logs:TagResource", "logs:ListTagsForResource",
    "codebuild:CreateProject", "codebuild:UpdateProject", "codebuild:BatchGetProjects", "codebuild:StartBuild",
    "codebuild:BatchGetBuilds", "codebuild:ListTagsForResource",
  ]
}

resource "aws_iam_role" "tools_deployment" {
  count                = var.enable_tools_deployment ? 1 : 0
  name                 = "${var.name_prefix}-tools-trusted-deployment"
  max_session_duration = 3600
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Allow", Action = "sts:AssumeRoleWithWebIdentity",
    Principal = { Federated = data.aws_iam_openid_connect_provider.github.arn },
    Condition = { StringEquals = {
      "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com",
      "token.actions.githubusercontent.com:sub" = "repo:${var.repository}:environment:adp-tools-deploy-${var.environment}",
    } },
  }] })
}

resource "aws_iam_role_policy" "tools_deployment" {
  count = var.enable_tools_deployment ? 1 : 0
  name  = "tools-platform-release"
  role  = aws_iam_role.tools_deployment[0].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Sid = "AllowDeclaredAPIs", Effect = "Allow", Action = local.tools_actions, Resource = "*" },
    { Sid = "DenyOtherAPIs", Effect = "Deny", NotAction = local.tools_actions, Resource = "*" },
    { Sid = "DenyOtherClusters", Effect = "Deny", Action = "eks:DescribeCluster", NotResource = local.tools_cluster },
    { Sid = "DenyOtherParameterReads", Effect = "Deny", Action = "ssm:GetParameter", NotResource = local.tools_ssm_read },
    { Sid = "DenyOtherParameterWrites", Effect = "Deny", Action = "ssm:PutParameter", NotResource = local.tools_ssm_release },
    { Sid = "DenyOtherStateObjects", Effect = "Deny", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], NotResource = [local.tools_state_keys, local.tools_build_source] },
    { Sid = "DenyOtherBuckets", Effect = "Deny", Action = "s3:ListBucket", NotResource = local.tools_state },
    { Sid = "DenyOtherRepositories", Effect = "Deny", NotAction = "ecr:GetAuthorizationToken", NotResource = local.tools_repository,
    Condition = { "ForAnyValue:StringLike" = { "aws:CalledVia" = ["ecr.amazonaws.com"] } } },
    { Sid = "DenyOtherRepositoryWrites", Effect = "Deny", Action = [
      "ecr:CreateRepository", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage",
      "ecr:PutLifecyclePolicy", "ecr:PutImageScanningConfiguration", "ecr:PutImageTagMutability", "ecr:TagResource",
    ], NotResource = local.tools_repository },
    { Sid = "DenyOtherTables", Effect = "Deny", Action = "dynamodb:*", NotResource = [local.tools_table, "${local.tools_table}/*"] },
    { Sid = "DenyKeyDestruction", Effect = "Deny", Action = ["kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:DeleteImportedKeyMaterial"], Resource = "*" },
    { Sid = "DenyOtherRoles", Effect = "Deny", Action = "iam:*", NotResource = local.tools_roles },
    { Sid = "DenyPassRoleElsewhere", Effect = "Deny", Action = "iam:PassRole", Resource = "*",
    Condition = { "ForAnyValue:StringNotEquals" = { "iam:PassedToService" = ["bedrock-agentcore.amazonaws.com", "lambda.amazonaws.com", "codebuild.amazonaws.com"] } } },
    { Sid = "DenyGatewayDeletion", Effect = "Deny", Action = "bedrock-agentcore:DeleteGateway", Resource = "*" },
    { Sid = "DenyOtherFunctions", Effect = "Deny", Action = "lambda:*", NotResource = [local.tools_function, "${local.tools_function}:*"] },
    # logs:DescribeLogGroups is a list call with no resource ARN, so a blanket
    # "logs:*" deny on other groups also denies the read Terraform needs before
    # it can create the tools groups. Pin the deny to the resource-bound actions.
    { Sid = "DenyOtherLogGroups", Effect = "Deny", Action = [
      "logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy",
      "logs:TagResource", "logs:UntagResource", "logs:ListTagsForResource", "logs:CreateLogStream", "logs:DeleteLogStream",
      "logs:PutLogEvents", "logs:GetLogEvents", "logs:FilterLogEvents", "logs:PutSubscriptionFilter", "logs:DeleteSubscriptionFilter",
      "logs:PutMetricFilter", "logs:DeleteMetricFilter", "logs:AssociateKmsKey", "logs:DisassociateKmsKey", "logs:PutDataProtectionPolicy",
    ], NotResource = concat(local.tools_log_groups, [for group in local.tools_log_groups : "${group}:*"]) },
    { Sid = "DenyOtherBuildProjects", Effect = "Deny", Action = "codebuild:*", NotResource = [local.tools_build_project, "${local.tools_build_project}:*"] },
  ] })
}

resource "aws_eks_access_entry" "tools_deployment" {
  count         = var.enable_tools_deployment ? 1 : 0
  cluster_name  = var.cluster_name
  principal_arn = aws_iam_role.tools_deployment[0].arn
  type          = "STANDARD"
}

resource "aws_eks_access_policy_association" "tools_deployment" {
  count         = var.enable_tools_deployment ? 1 : 0
  cluster_name  = var.cluster_name
  principal_arn = aws_eks_access_entry.tools_deployment[0].principal_arn
  # Edit, not admin: the façade release applies a Deployment, Service,
  # ServiceAccount and CronJob in the gateway namespace and nothing else.
  policy_arn = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSEditPolicy"
  access_scope {
    type       = "namespace"
    namespaces = ["adp-gateway"]
  }
  depends_on = [aws_eks_access_entry.tools_deployment]
}

output "tools_deployment_role_arn" {
  value = var.enable_tools_deployment ? aws_iam_role.tools_deployment[0].arn : null
}
