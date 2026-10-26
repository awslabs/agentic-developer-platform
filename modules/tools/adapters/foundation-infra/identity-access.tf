resource "aws_iam_role_policy" "atlassian_mcp_identity" {
  count = var.atlassian_mcp_identity_enabled ? 1 : 0
  name  = "adp-tools-atlassian-mcp-identity"
  role  = aws_iam_role.runtime.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "McpUserWorkloadToken"
        Effect = "Allow"
        Action = ["bedrock-agentcore:GetWorkloadAccessTokenForUserId"]
        Resource = [
          "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:workload-identity-directory/default",
          "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:workload-identity-directory/default/workload-identity/adp-tools-${var.environment}-atlassian-mcp-oauth-user"
        ]
      },
      {
        Sid    = "McpUserProviderToken"
        Effect = "Allow"
        Action = ["bedrock-agentcore:GetResourceOauth2Token"]
        Resource = [
          "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:workload-identity-directory/default",
          "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:workload-identity-directory/default/workload-identity/adp-tools-${var.environment}-atlassian-mcp-oauth-user",
          "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:token-vault/default",
          "arn:aws:bedrock-agentcore:${var.aws_region}:${var.aws_account_id}:token-vault/default/oauth2credentialprovider/adp-tools-${var.environment}-atlassian-mcp-user"
        ]
      }
    ]
  })
}
