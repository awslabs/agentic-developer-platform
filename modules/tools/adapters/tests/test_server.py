import json

import pytest
from fastapi.testclient import TestClient

from tool_adapters.config import ConfigurationError, load_configuration
from tool_adapters.server import application, create_app


def test_foundation_health_metadata_and_readiness_work_without_core(configuration):
    with TestClient(create_app(configuration, source_revision="a" * 40)) as client:
        assert client.get("/healthz").json()["status"] == "ok"
        assert set(client.get("/contract").json()) == {"service", "contract_version", "schema_sha256"}
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["mode"] == "foundation"
        assert ready.json()["execution_enabled"] is False


@pytest.mark.parametrize(
    "path",
    [
        "/internal/v1/tools/atlassian/mcp",
        "/internal/v1/tools/github/mcp",
        "/internal/v1/tools/slack/mcp",
        "/internal/v1/tools/jira/mcp",
        "/internal/v1/tool-adapters/observe",
        "/internal/v1/tool-adapters/authorize",
    ],
)
def test_direct_or_forged_requests_are_denied_without_echoing_credentials(configuration, path):
    with TestClient(create_app(configuration, source_revision="a" * 40)) as client:
        for headers in (
            {},
            {
                "Authorization": "Bearer header-secret-sentinel",
                "x-caller-identity": "forged",
                "x-adp-edge-provenance": "forged",
                "x-adp-assertion": "forged",
            },
        ):
            response = client.post(path, headers=headers, content="body-secret-sentinel")
            assert response.status_code == 403
            assert response.json() == {"error": "adapter_authority_required"}
            assert "sentinel" not in response.text


@pytest.mark.parametrize("revision", [None, "bad", "b" * 40])
def test_unmatched_build_never_reports_ready(configuration, revision):
    with TestClient(create_app(configuration, source_revision=revision)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 503


def test_missing_configuration_does_not_load_cloud_credentials_or_report_ready(monkeypatch):
    monkeypatch.delenv("ADP_TOOL_ADAPTER_CONFIG", raising=False)
    with TestClient(application()) as client:
        assert client.get("/readyz").status_code == 503
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404


@pytest.mark.parametrize(
    "content",
    [
        '{"schema_version":"1.0","schema_version":"2.0"}',
        '{"client_secret":"config-secret-sentinel"}',
        "not json",
        "x" * 65537,
    ],
)
def test_bad_protected_configuration_is_bounded_and_does_not_leak(tmp_path, monkeypatch, content, capsys):
    path = tmp_path / "config.json"
    path.write_text(content)
    with pytest.raises(ConfigurationError, match="^tool_adapter_configuration_invalid$"):
        load_configuration(str(path))
    monkeypatch.setenv("ADP_TOOL_ADAPTER_CONFIG", str(path))
    with TestClient(application()) as client:
        assert client.get("/readyz").status_code == 503
        assert "sentinel" not in client.get("/contract").text
    assert "sentinel" not in str(capsys.readouterr())


def test_loads_only_versioned_configuration(tmp_path, configuration):
    path = tmp_path / "config.json"
    path.write_text(configuration.model_dump_json())
    assert load_configuration(str(path)) == configuration
    changed = json.loads(path.read_text())
    changed["mode"] = "active"
    path.write_text(json.dumps(changed))
    with pytest.raises(ConfigurationError):
        load_configuration(str(path))
