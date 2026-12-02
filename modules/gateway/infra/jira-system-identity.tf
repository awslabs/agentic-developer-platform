# Admin-managed Jira credentials stay in AgentCore Identity. Core may register
# providers; only the separate adapter runtime may retrieve their API keys.
locals {
  gateway_jira_system_workload_statements = [
    {
      Sid    = "JiraSystemWorkloadSetup"
      Effect = "Allow"
      Action = ["bedrock-agentcore:GetWorkloadIdentity", "bedrock-agentcore:CreateWorkloadIdentity"]
      Resource = [
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:workload-identity-directory/default",
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:workload-identity-directory/default/workload-identity/adp-tools-${var.environment}-atlassian-mcp-system"
      ]
    }
  ]
  gateway_jira_system_provider_statements = [
    {
      Sid    = "JiraSystemProviderSetup"
      Effect = "Allow"
      Action = ["bedrock-agentcore:CreateApiKeyCredentialProvider", "bedrock-agentcore:UpdateApiKeyCredentialProvider", "bedrock-agentcore:DeleteApiKeyCredentialProvider"]
      Resource = [
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:token-vault/default",
        "arn:aws:bedrock-agentcore:${var.aws_region}:${data.aws_caller_identity.current.account_id}:token-vault/default/apikeycredentialprovider/adp-tools-${var.environment}-atlassian-mcp-system-*"
      ]
    },
    {
      # AgentCore creates/updates/deletes the backing secret using the caller's
      # authority, even when the API-key provider uses managed secret storage.
      # Keep key retrieval on the adapter role and restrict these writes to
      # AgentCore-mediated calls for this environment's shared Jira providers.
      Sid      = "JiraSystemManagedSecretLifecycle"
      Effect   = "Allow"
      Action   = ["secretsmanager:CreateSecret", "secretsmanager:PutSecretValue", "secretsmanager:DeleteSecret"]
      Resource = "arn:aws:secretsmanager:${var.aws_region}:${data.aws_caller_identity.current.account_id}:secret:bedrock-agentcore-identity!default/apikey/adp-tools-${var.environment}-atlassian-mcp-system-*"
      Condition = {
        "ForAnyValue:StringEquals" = {
          "aws:CalledVia" = "bedrock-agentcore.amazonaws.com"
        }
      }
    }
  ]
}
