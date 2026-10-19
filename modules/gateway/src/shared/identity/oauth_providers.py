"""Default consent requests and accepted persisted grants for user-owned OAuth."""

PROVIDER_SCOPES = {
    "github": ("github", ["read:user"]),
    "atlassian": ("jira", ["read:jira-work", "read:me", "offline_access"]),
    "slack": ("slack", ["users:read"]),
}

# Optional scopes are accepted only when already recorded by an approved owned
# connection. This allowlist does not add them to the default consent request.
PROVIDER_ALLOWED_SCOPES = {
    "github": frozenset({"read:user"}),
    "atlassian": frozenset({"read:jira-work", "read:me", "offline_access"}),
    "slack": frozenset({"users:read", "chat:write"}),
}

VENDOR_TOOL_SCOPES = {
    "github___get_user": "read:user",
    "jira___get_issue": "read:jira-work",
    "slack___get_user": "users:read",
    "slack___post_message": "chat:write",
}


def approved_oauth_scopes(provider, persisted):
    """Read the exact saved grant; never infer scopes from provider defaults."""
    allowed = PROVIDER_ALLOWED_SCOPES.get(provider)
    if not allowed or not isinstance(persisted, dict) or set(persisted) != {"oauth_scopes"}:
        return None
    values = persisted["oauth_scopes"]
    if (
        not isinstance(values, list)
        or not values
        or any(not isinstance(value, str) or value not in allowed for value in values)
        or len(set(values)) != len(values)
    ):
        return None
    return list(values)
