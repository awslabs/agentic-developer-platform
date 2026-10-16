"""Keep the broker's Identity permissions on its service role, not agents."""

from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "infra" / "oauth-identity-policy.tf"
ROLE_POLICIES = Path(__file__).resolve().parents[2] / "infra" / "gateway-role-policies.tf"


def test_identity_policy_limits_user_token_and_consent_to_gateway_service():
    policy = SOURCE.read_text()
    # The statements are a local consumed by the consolidated identity managed
    # policy, which is attached to the gateway service role (#7944).
    assert "gateway_user_oauth_statements = [" in policy
    role_policies = ROLE_POLICIES.read_text()
    start = role_policies.index("gateway_role_identity_statements = concat(")
    identity = role_policies[start : role_policies.index("gateway_role_data_statements = concat(")]
    assert "local.gateway_user_oauth_statements," in identity
    attachment = role_policies[role_policies.index('resource "aws_iam_role_policy_attachment" "gateway_role"') :]
    assert "role       = local.gateway_service_irsa_role_name" in attachment[: attachment.index("\n}\n")]
    assert "bedrock-agentcore:GetWorkloadAccessTokenForUserId" in policy
    assert "bedrock-agentcore:GetResourceOauth2Token" in policy
    assert "bedrock-agentcore:CompleteResourceTokenAuth" in policy
    assert "workload-identity/adp-tools-${var.environment}-oauth-user" in policy
    assert "oauth2credentialprovider/adp-tools-${var.environment}-*-user" in policy
    assert 'Resource = "*"' not in policy
