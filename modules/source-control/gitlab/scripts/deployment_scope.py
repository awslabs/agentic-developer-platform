"""Bind optional account-scoped GitHub environments without changing AWS names."""
import re

FIELDS = {"deployment_scope", "github_environment"}


def target(config, account, environment, role):
    scope = config.get("deployment_scope", "legacy")
    if (scope not in {"legacy", "account"}
            or not re.fullmatch(r"[0-9]{12}", account)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", environment)
            or FIELDS & set(config) not in (set(), FIELDS)):
        raise ValueError("gitlab_deployment_scope_invalid")
    name = f"adp-gitlab-deploy-{environment}" + (f"-{account}" if scope == "account" else "")
    if ((scope == "account" or FIELDS & set(config)) and config.get("github_environment") != name
            or scope == "account" and role != f"arn:aws:iam::{account}:role/adp-{environment}-gitlab-trusted-deployment"):
        raise ValueError("gitlab_deployment_scope_mismatch")
    return scope, name


def validate(config, env, account, environment, region, role):
    scope, name = target(config, account, environment, role)
    # Older local configs remain valid for the legacy path. Every maintained
    # workflow now passes the independently selected target. Account mode
    # always requires it, and never falls back to another environment.
    if scope == "account" or "SELECTED_GITHUB_ENVIRONMENT" in env:
        if not (env.get("DEPLOYMENT_SCOPE") == scope
                and env.get("SELECTED_GITHUB_ENVIRONMENT") == name
                and env.get("SELECTED_ROLE_ARN") == role
                and env.get("SELECTED_REGION") == region
                and role == f"arn:aws:iam::{account}:role/adp-{environment}-gitlab-trusted-deployment"):
            raise ValueError("gitlab_selected_deployment_target_mismatch")
    return scope, name
