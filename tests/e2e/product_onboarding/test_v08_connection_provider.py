"""The live handoff fixture must not redistribute a broad provider credential."""

from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_v08_connection import installation_token


@pytest.mark.parametrize("status,payload,accepted", [
    (200, {"total_count": 1, "repositories": [{"id": 123}]}, True),
    (403, {}, False),
    (302, {}, False),
    (200, {"total_count": 2, "repositories": [{"id": 123}, {"id": 456}]}, False),
    (200, {"total_count": 1, "repositories": [{"id": 456}]}, False),
    (200, {"total_count": 0, "repositories": []}, False),
])
def test_handoff_uses_only_verified_workflow_installation_scope(monkeypatch, status, payload, accepted):
    monkeypatch.setenv("GH_TOKEN", "offline-ephemeral-token")
    monkeypatch.setenv("GITHUB_REPOSITORY_ID", "123")
    calls = []

    def observe(url, **kwargs):
        calls.append(url)
        assert url == "https://api.github.com/installation/repositories?per_page=2"
        assert kwargs["allow_redirects"] is False and kwargs["timeout"] == 20
        assert kwargs["headers"]["Authorization"] == "Bearer offline-ephemeral-token"
        return SimpleNamespace(status_code=status, json=lambda: payload)

    monkeypatch.setattr("requests.get", observe)
    if accepted:
        token, evidence = installation_token()
        assert token == "offline-ephemeral-token"
        assert evidence == {"repository_id": "123", "provider_status": 200, "repository_count": 1}
        assert token not in str(evidence)
    else:
        with pytest.raises(ValueError, match="GitHub|workflow repository"):
            installation_token()
    assert len(calls) == 1
