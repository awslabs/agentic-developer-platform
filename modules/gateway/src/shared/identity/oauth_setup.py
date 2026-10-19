"""Deployment-owned OAuth app registration and metadata; never returns credentials."""

from __future__ import annotations

import json
import re
import secrets
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import HTTPException

from src.shared.config import get_settings
from src.shared.identity.oauth_providers import PROVIDER_SCOPES
from src.shared.identity.slack_setup import AUTOMATION, SLACK_USER_METADATA, automate_slack, slack_manifest

PROVIDER_APPS = {
    "github": ("GithubOauth2", "https://github.com/settings/developers"),
    "atlassian": ("AtlassianOauth2", "https://developer.atlassian.com/console/myapps/"),
    "slack": ("CustomOauth2", "https://api.slack.com/apps"),
}


def identity_config(settings):
    parsed = urlparse(settings.oauth_return_url)
    if (
        re.fullmatch(r"adp-tools-[A-Za-z0-9_-]+-oauth-user", settings.oauth_workload_name) is None
        or parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("/auth/connections/oauth/return", "/api/auth/connections/oauth/return")
    ):
        raise HTTPException(503, detail={"error": "oauth_unavailable", "message": "OAuth setup is incomplete. Contact a platform administrator."})
    return settings.oauth_workload_name, settings.oauth_return_url


class OAuthAppSetup:
    def __init__(self, settings, control, secret_store=None):
        self.settings = settings
        self.control = control
        self.secret_store = secret_store

    def provider_name(self, provider):
        if provider not in PROVIDER_APPS:
            raise HTTPException(404, detail={"error": "unknown_provider"})
        workload, _ = identity_config(self.settings)
        return f"{workload.removesuffix('-oauth-user')}-{provider}-user"

    def secret_name(self, provider):
        self.provider_name(provider)
        workload_name, _ = identity_config(self.settings)
        environment = workload_name.removeprefix("adp-tools-").removesuffix("-oauth-user")
        return f"adp/{environment}/connections/oauth/{provider}"

    def automate_slack(self, token, *, before_effects):
        return automate_slack(self, token, before_effects=before_effects)

    @staticmethod
    def _get(method, **kwargs):
        try:
            return method(**kwargs)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"ResourceNotFoundException", "ResourceNotFound"}:
                return None
            raise

    def status(self, provider, *, admin=False):
        name = self.provider_name(provider)
        workload_name, return_url = identity_config(self.settings)
        workload = self._get(self.control.get_workload_identity, name=workload_name)
        app = self._get(self.control.get_oauth2_credential_provider, name=name)
        state = "setup_required"
        if workload and return_url not in workload.get("allowedResourceOauth2ReturnUrls", []):
            state = "deployment_incomplete"
        if app is not None:
            if app.get("credentialProviderVendor") != PROVIDER_APPS[provider][0] and not (
                provider == "slack" and app.get("credentialProviderVendor") == "SlackOauth2"
            ):
                state = "unavailable"
            elif (
                provider == "slack"
                and app.get("credentialProviderVendor") == "CustomOauth2"
                and (
                    app.get("oauth2ProviderConfigOutput", {})
                    .get("customOauth2ProviderConfig", {})
                    .get("oauthDiscovery", {})
                    .get("authorizationServerMetadata")
                    != SLACK_USER_METADATA
                )
            ):
                state = "unavailable"
            elif not workload or return_url not in workload.get("allowedResourceOauth2ReturnUrls", []):
                state = "deployment_incomplete"
            elif app.get("status") == "READY":
                state = "registered"
            else:
                state = "unavailable"
        saved = {}
        if provider == "slack" and self.secret_store:
            stored = self._get(self.secret_store.get_secret_value, SecretId=self.secret_name(provider))
            saved = json.loads(stored["SecretString"]) if stored else {}
            if not isinstance(saved, dict):
                raise ValueError("invalid Slack setup record")
            # Registration can succeed before Slack accepts the callback.
            # Keep Connect unavailable while automated setup still needs resume.
            if not admin and state == "registered" and saved.get("automation") == AUTOMATION and saved.get("stage") != "ready":
                state = "setup_required"
        result = {"provider": provider, "service": PROVIDER_SCOPES[provider][0], "status": state}
        if admin:
            result.update({"developer_url": PROVIDER_APPS[provider][1], "scopes": PROVIDER_SCOPES[provider][1]})
            if provider == "slack":
                result["manifest"] = slack_manifest()
                if saved.get("automation") == AUTOMATION:
                    result["automation_state"] = saved.get("stage", "unavailable")
                    if isinstance(saved.get("app_id"), str) and re.fullmatch(r"A[A-Z0-9]{8,63}", saved["app_id"]):
                        result["developer_url"] = f"https://api.slack.com/apps/{saved['app_id']}"
            if app:
                callback = app.get("callbackUrl", "")
                parsed = urlparse(callback)
                if (
                    parsed.scheme == "https"
                    and parsed.netloc == f"bedrock-agentcore.{self.settings.aws_region}.amazonaws.com"
                    and parsed.path.startswith("/identities/oauth2/callback/")
                    and not parsed.query
                    and not parsed.fragment
                ):
                    result["callback_url"] = callback
        return result

    def register(self, provider, client_id, client_secret, *, before_effects):
        """Create only. Existing apps are never changed, including after a timeout."""
        name = self.provider_name(provider)
        workload_name, return_url = identity_config(self.settings)
        if self._get(self.control.get_oauth2_credential_provider, name=name) is not None:
            raise HTTPException(409, detail={"error": "oauth_app_exists", "message": "An app is already registered. Refresh to view its setup."})
        workload = self._get(self.control.get_workload_identity, name=workload_name)
        if workload and return_url not in workload.get("allowedResourceOauth2ReturnUrls", []):
            raise HTTPException(409, detail={"error": "oauth_return_mismatch", "message": "The deployment return URL needs an operator update."})
        secret_name = self.secret_name(provider)
        # A prior interrupted attempt may have stored the secret. Resume only
        # with identical credentials; never overwrite a pre-existing secret.
        stored = self._get(self.secret_store.get_secret_value, SecretId=secret_name)
        if stored:
            try:
                saved = json.loads(stored["SecretString"])
                matches = secrets.compare_digest(saved["client_id"].encode(), client_id.encode()) and secrets.compare_digest(
                    saved["client_secret"].encode(), client_secret.encode()
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                matches = False
            if not matches:
                raise HTTPException(
                    409, detail={"error": "oauth_secret_exists", "message": "Stored app credentials differ. Ask an operator to reconcile this setup."}
                )
        before_effects()
        if not workload:
            try:
                self.control.create_workload_identity(name=workload_name, allowedResourceOauth2ReturnUrls=[return_url])
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ConflictException":
                    raise
                workload = self.control.get_workload_identity(name=workload_name)
                if return_url not in workload.get("allowedResourceOauth2ReturnUrls", []):
                    raise HTTPException(409, detail={"error": "oauth_return_mismatch"}) from None
        if not stored:
            self.secret_store.create_secret(Name=secret_name, SecretString=json.dumps({"client_id": client_id, "client_secret": client_secret}))
        config = {
            "clientId": client_id,
            "clientSecretSource": "EXTERNAL",
            "clientSecretConfig": {"secretId": secret_name, "jsonKey": "client_secret"},
        }
        if provider == "slack":
            config.update(
                {"oauthDiscovery": {"authorizationServerMetadata": SLACK_USER_METADATA}, "clientAuthenticationMethod": "CLIENT_SECRET_BASIC"}
            )
        self.control.create_oauth2_credential_provider(
            name=name,
            credentialProviderVendor=PROVIDER_APPS[provider][0],
            oauth2ProviderConfigInput={f"{'custom' if provider == 'slack' else provider}Oauth2ProviderConfig": config},
        )
        return self.status(provider, admin=True)


def get_oauth_setup():
    settings = get_settings()
    config = Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 1})
    return OAuthAppSetup(
        settings,
        boto3.client("bedrock-agentcore-control", region_name=settings.aws_region, config=config),
        boto3.client("secretsmanager", region_name=settings.aws_region, config=config),
    )
