"""Registration preserves existing apps, credentials and unrelated connections."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException

from src.shared.identity.oauth_setup import OAuthAppSetup
from src.shared.identity.slack_setup import SLACK_USER_METADATA

WORKLOAD = "adp-tools-dev-oauth-user"
RETURN = "https://dashboard.example.test/api/auth/connections/oauth/return"
CALLBACK = "https://bedrock-agentcore.us-east-1.amazonaws.com/identities/oauth2/callback/unique"


def missing():
    return ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "not found"}}, "Get")


@pytest.fixture
def setup():
    control, sm = MagicMock(), MagicMock()
    control.get_workload_identity.return_value = {"allowedResourceOauth2ReturnUrls": [RETURN]}
    control.get_oauth2_credential_provider.return_value = {
        "credentialProviderVendor": "AtlassianOauth2",
        "status": "READY",
        "callbackUrl": CALLBACK,
        "clientSecretArn": {"secretArn": "private-arn"},
        "oauth2ProviderConfigOutput": {"clientId": "private-client"},
    }
    sm.get_secret_value.side_effect = missing()
    return OAuthAppSetup(SimpleNamespace(oauth_workload_name=WORKLOAD, oauth_return_url=RETURN, aws_region="us-east-1"), control, sm)


def test_readiness_returns_metadata_only(setup):
    assert setup.status("atlassian") == {"provider": "atlassian", "service": "jira", "status": "registered"}
    guide = setup.status("atlassian", admin=True)
    assert guide["callback_url"] == CALLBACK
    assert "private" not in json.dumps(guide)
    setup.secret_store.get_secret_value.assert_not_called()


@pytest.mark.parametrize("failure", ["workload", "provider", "vendor", "return", "status"])
def test_incomplete_setup_is_never_registered(setup, failure):
    if failure == "workload":
        setup.control.get_workload_identity.side_effect = missing()
    elif failure == "provider":
        setup.control.get_oauth2_credential_provider.side_effect = missing()
    elif failure == "vendor":
        setup.control.get_oauth2_credential_provider.return_value["credentialProviderVendor"] = "GithubOauth2"
    elif failure == "return":
        setup.control.get_workload_identity.return_value = {"allowedResourceOauth2ReturnUrls": ["https://other.test"]}
    else:
        setup.control.get_oauth2_credential_provider.return_value["status"] = "CREATE_FAILED"
    assert setup.status("atlassian")["status"] != "registered"


def test_unknown_read_error_cannot_be_misread_as_permission_to_create(setup):
    setup.control.get_oauth2_credential_provider.side_effect = ClientError({"Error": {"Code": "AccessDeniedException"}}, "Get")
    with pytest.raises(ClientError):
        setup.register("atlassian", "id", "secret", before_effects=MagicMock())
    setup.control.create_oauth2_credential_provider.assert_not_called()
    setup.secret_store.create_secret.assert_not_called()


def test_existing_app_cannot_be_replaced(setup):
    with pytest.raises(HTTPException) as error:
        setup.register("atlassian", "new-id", "new-secret", before_effects=MagicMock())
    assert error.value.status_code == 409
    setup.control.create_oauth2_credential_provider.assert_not_called()
    setup.secret_store.get_secret_value.assert_not_called()


@pytest.mark.parametrize("provider,vendor", [("github", "GithubOauth2"), ("atlassian", "AtlassianOauth2"), ("slack", "CustomOauth2")])
def test_each_provider_registers_independently_with_external_secret(setup, provider, vendor):
    app = {**setup.control.get_oauth2_credential_provider.return_value, "credentialProviderVendor": vendor}
    if provider == "slack":
        app["oauth2ProviderConfigOutput"] = {"customOauth2ProviderConfig": {"oauthDiscovery": {"authorizationServerMetadata": SLACK_USER_METADATA}}}
    setup.control.get_oauth2_credential_provider.side_effect = [missing(), app]
    setup.control.get_workload_identity.side_effect = [missing(), {"allowedResourceOauth2ReturnUrls": [RETURN]}]
    effects = MagicMock()
    result = setup.register(provider, "id", "secret", before_effects=effects)
    effects.assert_called_once()
    setup.control.create_workload_identity.assert_called_once_with(name=WORKLOAD, allowedResourceOauth2ReturnUrls=[RETURN])
    args = setup.control.create_oauth2_credential_provider.call_args.kwargs
    assert args["name"] == f"adp-tools-dev-{provider}-user"
    assert args["credentialProviderVendor"] == vendor
    assert args["oauth2ProviderConfigInput"][f"{'custom' if provider == 'slack' else provider}Oauth2ProviderConfig"]["clientSecretConfig"] == {
        "secretId": f"adp/dev/connections/oauth/{provider}",
        "jsonKey": "client_secret",
    }
    assert "secret" not in json.dumps(result)
    assert "clientSecret" not in args["oauth2ProviderConfigInput"][f"{'custom' if provider == 'slack' else provider}Oauth2ProviderConfig"]


@pytest.mark.parametrize("same", [True, False])
def test_retry_preserves_preexisting_secret(setup, same):
    app = setup.control.get_oauth2_credential_provider.return_value
    setup.control.get_oauth2_credential_provider.side_effect = [missing(), app]
    setup.secret_store.get_secret_value.side_effect = None
    setup.secret_store.get_secret_value.return_value = {
        "SecretString": json.dumps({"client_id": "id", "client_secret": "secret" if same else "other"})
    }
    if same:
        assert setup.register("atlassian", "id", "secret", before_effects=MagicMock())["status"] == "registered"
    else:
        with pytest.raises(HTTPException) as error:
            setup.register("atlassian", "id", "secret", before_effects=MagicMock())
        assert error.value.status_code == 409
        setup.control.create_oauth2_credential_provider.assert_not_called()
    setup.secret_store.create_secret.assert_not_called()


@pytest.mark.parametrize("stage,expected", [("creating", "setup_required"), ("credentials_saved", "setup_required"), ("ready", "registered")])
def test_slack_connect_waits_for_automated_callback_readback(setup, stage, expected):
    from src.shared.identity.slack_setup import AUTOMATION

    setup.control.get_oauth2_credential_provider.return_value = {
        "credentialProviderVendor": "CustomOauth2",
        "status": "READY",
        "callbackUrl": CALLBACK,
        "oauth2ProviderConfigOutput": {"customOauth2ProviderConfig": {"oauthDiscovery": {"authorizationServerMetadata": SLACK_USER_METADATA}}},
    }
    setup.secret_store.get_secret_value.side_effect = None
    setup.secret_store.get_secret_value.return_value = {
        "SecretString": json.dumps({"automation": AUTOMATION, "stage": stage, "client_secret": "private-secret"})
    }
    assert setup.status("slack") == {"provider": "slack", "service": "slack", "status": expected}
    admin = setup.status("slack", admin=True)
    assert admin["status"] == "registered" and admin["automation_state"] == stage and admin["callback_url"] == CALLBACK
    assert "private-secret" not in json.dumps(admin)
