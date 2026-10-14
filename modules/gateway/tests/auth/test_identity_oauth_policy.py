"""Keep the broker's Identity permissions on its service role, not agents."""

from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "infra" / "oauth-identity-policy.tf"


def test_identity_policy_limits_user_token_and_consent_to_gateway_service():
    policy = SOURCE.read_text()
    assert "role = local.gateway_service_irsa_role_name" in policy
    assert "bedrock-agentcore:GetWorkloadAccessTokenForUserId" in policy
    assert "bedrock-agentcore:GetResourceOauth2Token" in policy
    assert "bedrock-agentcore:CompleteResourceTokenAuth" in policy
    assert "workload-identity/adp-tools-${var.environment}-oauth-user" in policy
    assert "oauth2credentialprovider/adp-tools-${var.environment}-*-user" in policy
    assert 'Resource = "*"' not in policy
