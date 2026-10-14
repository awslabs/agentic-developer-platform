"""Provider-to-service scope contract for user-owned AgentCore OAuth pointers."""

PROVIDER_SCOPES = {
    "github": ("github", ["read:user"]),
    "atlassian": ("jira", ["read:jira-work"]),
    "slack": ("slack", ["users:read"]),
}
