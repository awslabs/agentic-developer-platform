"""Provider authentication and refusal tests; no actual GitHub or AWS requests."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_v08_github import GitHubAppTransport, configured_transport


def test_transport_uses_app_and_installation_credentials_only_at_their_endpoints(monkeypatch):
    monkeypatch.setattr("jwt.encode", lambda *_args, **_kwargs: "offline-app-jwt")
    calls = []

    def send(method, url, **kwargs):
        calls.append((method, url, kwargs))
        assert kwargs["allow_redirects"] is False and kwargs["timeout"] == 30
        if url.endswith("/access_tokens"):
            assert method == "POST" and kwargs["headers"]["Authorization"] == "Bearer offline-app-jwt"
            return SimpleNamespace(status_code=201, json=lambda: {"token": "offline-installation-token",
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()})
        if "/app/installations/" in url:
            assert kwargs["headers"]["Authorization"] == "Bearer offline-app-jwt"
            return SimpleNamespace(status_code=200, json=lambda: {"id": 17})
        assert kwargs["headers"]["Authorization"] == "Bearer offline-installation-token"
        return SimpleNamespace(status_code=204 if method == "DELETE" else 200, json=lambda: {"id": 91})

    transport = GitHubAppTransport("2", "offline-private-key", "17", send=send)
    assert transport("GET", "/app/installations/17") == (200, {"id": 17})
    assert transport("GET", "/repositories/91") == (200, {"id": 91})
    assert transport("DELETE", "/repos/example/owned") == (204, None)
    assert len(calls) == 4
    assert "offline-private-key" not in repr(transport) and "offline-installation-token" not in repr(transport)


@pytest.mark.parametrize("method,path", [("POST", "/repos/example/template/generate"), ("PATCH", "/repos/example/template"),
                                          ("GET", "/app/installations/18"), ("GET", "/repositories/91?redirect=other"),
                                          ("DELETE", "/repos/example/../shared")])
def test_transport_refuses_provider_creation_or_unrelated_app_requests(method, path):
    transport = GitHubAppTransport("2", "offline-private-key", "17", send=lambda *_args, **_kwargs: pytest.fail("No provider request"))
    with pytest.raises(ValueError, match="bounded reads"):
        transport(method, path)


@pytest.mark.parametrize("status", [302, 401, 403, 404, 429, 503])
def test_provider_refusal_never_exports_error_body(monkeypatch, status):
    monkeypatch.setattr("jwt.encode", lambda *_args, **_kwargs: "offline-app-jwt")
    response = SimpleNamespace(status_code=status, json=lambda: pytest.fail("Error body must stay out of evidence"))
    transport = GitHubAppTransport("2", "offline-private-key", "17", send=lambda *_args, **_kwargs: response)
    assert transport("GET", "/app/installations/17") == (status, None)


def test_missing_configuration_refuses_before_secrets_or_provider_access(monkeypatch):
    monkeypatch.setattr("boto3.client", lambda *_args, **_kwargs: pytest.fail("No AWS request"))
    with pytest.raises(ValueError, match="PRODUCT_V08_GITHUB_APP_SECRET_ARN"):
        configured_transport(environ={})


@pytest.mark.parametrize("fault", [None, "selection", "permission", "template", "owner"])
def test_configuration_checks_existing_installation_and_template_without_mutation(monkeypatch, fault):
    installation = {"id": 17, "repository_selection": "all", "account": {"id": 42},
                    "permissions": {"administration": "write", "contents": "write"}}
    template = {"id": 91, "is_template": True, "owner": {"id": 42}}
    if fault == "selection":
        installation["repository_selection"] = "selected"
    elif fault == "permission":
        installation["permissions"]["administration"] = "read"
    elif fault == "template":
        template["is_template"] = False
    elif fault == "owner":
        template["owner"]["id"] = 99
    calls = []
    def github(method, path):
        calls.append((method, path))
        assert method == "GET"
        return 200, installation if path == "/app/installations/17" else template
    monkeypatch.setattr("tests.e2e.product_onboarding.product_v08_github.GitHubAppTransport", lambda *_args: github)
    monkeypatch.setattr("boto3.client", lambda *_args, **_kwargs: SimpleNamespace(
        get_secret_value=lambda **_kwargs: {"SecretString": json.dumps({"app_id": "2", "private_key": "offline-private-key"})}))
    env = {"PRODUCT_V08_GITHUB_APP_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture",
           "PRODUCT_V08_INSTALLATION_ID": "17", "PRODUCT_V08_CONNECTION_ID": "connection", "PRODUCT_V08_TEMPLATE_ID": "91"}
    if fault:
        with pytest.raises(ValueError, match="Repository acceptance needs"):
            configured_transport(environ=env)
    else:
        assert configured_transport(environ=env) == (github, installation, template, "connection")
    assert len(calls) == (1 if fault in ("selection", "permission") else 2)


@pytest.mark.parametrize("expiry", ["", "2020-01-01T00:00:00+00:00", "2030-01-01T00:00:00"])
def test_installation_token_requires_a_real_usable_provider_expiry(monkeypatch, expiry):
    monkeypatch.setattr("jwt.encode", lambda *_args, **_kwargs: "offline-app-jwt")
    response = SimpleNamespace(status_code=201, json=lambda: {"token": "offline-installation-token", "expires_at": expiry})
    transport = GitHubAppTransport("2", "offline-private-key", "17", send=lambda *_args, **_kwargs: response)
    with pytest.raises(ValueError):
        transport("GET", "/repositories/91")
    assert transport.token is None


@pytest.mark.parametrize("fault", [None, "mixed", "missing_id", "missing_key", "bad_arn"])
def test_separate_existing_secrets_are_read_only_and_require_explicit_complete_configuration(monkeypatch, fault):
    prefix = "arn:aws:secretsmanager:us-east-1:123456789012:secret:"
    env = {"PRODUCT_V08_GITHUB_APP_ID_SECRET_ARN": prefix + "existing-app-id",
           "PRODUCT_V08_GITHUB_APP_KEY_SECRET_ARN": prefix + "existing-app-key",
           "PRODUCT_V08_INSTALLATION_ID": "17", "PRODUCT_V08_CONNECTION_ID": "connection", "PRODUCT_V08_TEMPLATE_ID": "91"}
    if fault == "mixed":
        env["PRODUCT_V08_GITHUB_APP_SECRET_ARN"] = prefix + "combined"
    elif fault == "missing_id":
        del env["PRODUCT_V08_GITHUB_APP_ID_SECRET_ARN"]
    elif fault == "missing_key":
        del env["PRODUCT_V08_GITHUB_APP_KEY_SECRET_ARN"]
    elif fault == "bad_arn":
        env["PRODUCT_V08_GITHUB_APP_KEY_SECRET_ARN"] = "infer-this-secret"
    reads = []

    def read(*, SecretId):
        reads.append(SecretId)
        return {"SecretString": "2\n" if SecretId.endswith("existing-app-id") else "offline-private-key\n"}

    def client(service, *, region_name):
        assert service == "secretsmanager" and region_name == "us-east-1"
        return SimpleNamespace(get_secret_value=read)

    def transport(app_id, key, installation_id):
        assert (app_id, key, installation_id) == ("2", "offline-private-key", "17")

        def github(method, path):
            assert method == "GET"
            if path == "/app/installations/17":
                return 200, {"id": 17, "repository_selection": "all", "account": {"id": 42},
                             "permissions": {"administration": "write", "contents": "write"}}
            assert path == "/repositories/91"
            return 200, {"id": 91, "is_template": True, "owner": {"id": 42}}

        return github

    monkeypatch.setattr("boto3.client", client)
    monkeypatch.setattr("tests.e2e.product_onboarding.product_v08_github.GitHubAppTransport", transport)
    if fault:
        with pytest.raises(ValueError, match="either|invalid protected"):
            configured_transport(environ=env)
        assert reads == []
    else:
        _, installation, template, connection = configured_transport(environ=env)
        assert (installation["id"], template["id"], connection) == (17, 91, "connection")
        assert reads == [prefix + "existing-app-id", prefix + "existing-app-key"]
