# User-scoped AgentCore OAuth (workload identity + token vault). Granted to the
# gateway service role through the consolidated identity policy in
# gateway-role-policies.tf (aws_iam_policy.gateway_role["identity"]).
locals {
  gateway_user_oauth_statements = [
    {
      Sid    = "UserScopedWorkloadToken"
      Effect = "Allow"
      Action = ["bedrock-agentcore:GetWorkloadAccessTokenForUserId"]
      Resource = [
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:workload-identity-directory/default",
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:workload-identity-directory/default/workload-identity/adp-tools-${var.environment}-oauth-user"
      ]
    },
    {
      Sid    = "UserOauthConsentAndToken"
      Effect = "Allow"
      Action = ["bedrock-agentcore:GetResourceOauth2Token", "bedrock-agentcore:CompleteResourceTokenAuth"]
      Resource = [
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:workload-identity-directory/default",
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:workload-identity-directory/default/workload-identity/adp-tools-${var.environment}-oauth-user",
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:token-vault/default",
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:token-vault/default/oauth2credentialprovider/adp-tools-${var.environment}-*-user"
      ]
    }
  ]
}
