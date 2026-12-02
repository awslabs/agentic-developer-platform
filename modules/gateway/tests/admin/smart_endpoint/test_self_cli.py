"""Self-service CLI command and transport tests."""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

CLI = Path(__file__).parents[3] / "cli"
sys.path.insert(0, str(CLI))
spec = importlib.util.spec_from_file_location("smart_endpoint_self_cli", CLI / "adp-smart-endpoint.py")
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


@pytest.mark.parametrize("action,enabled", [("enable", True), ("disable", False)])
def test_toggle_calls_self_service_put(monkeypatch, capsys, action, enabled):
    requests = []
    checked = []

    def request(method, path, body=None):
        requests.append((method, path, body))
        return {"persona_key": "claude-code", "enabled": enabled, "source": "preference", "revision": 1}

    monkeypatch.setattr(helper.common, "Api", lambda: SimpleNamespace(request=request))
    monkeypatch.setattr(helper.common, "ensure_can_mutate", checked.append)
    assert helper.main([action, "--json"]) == 0
    assert checked == ["smart_endpoint.self.write"]
    assert requests == [("PUT", "/me/smart-endpoint", {"persona_key": "claude-code", "enabled": enabled})]
    assert json.loads(capsys.readouterr().out)["detail"]["enabled"] is enabled


def test_status_reads_resolved_choice_without_mutation(monkeypatch, capsys):
    requests = []

    def request(method, path, body=None):
        requests.append((method, path, body))
        return {"persona_key": "claude-code", "enabled": False, "source": "platform_observed", "revision": None}

    monkeypatch.setattr(helper.common, "Api", lambda: SimpleNamespace(request=request))
    monkeypatch.setattr(helper.common, "ensure_can_mutate", lambda *_: pytest.fail("status must not mutate"))
    assert helper.main(["status", "--json"]) == 0
    assert requests == [("GET", "/me/smart-endpoint", None)]
    assert json.loads(capsys.readouterr().out)["detail"]["source"] == "platform_observed"


def test_failed_preflight_sends_no_write(monkeypatch, capsys):
    monkeypatch.setattr(helper.common, "Api", lambda: SimpleNamespace(request=lambda *_: pytest.fail("write was sent")))

    def deny(*_):
        raise helper.common.CliError("Not available", "feature_disabled", 5)

    monkeypatch.setattr(helper.common, "ensure_can_mutate", deny)
    assert helper.main(["enable", "--json"]) == 5
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "feature_disabled"


def test_malformed_result_is_not_success(monkeypatch, capsys):
    monkeypatch.setattr(helper.common, "Api", lambda: SimpleNamespace(request=lambda *_: {"enabled": "false"}))
    assert helper.main(["status", "--json"]) == 5
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_response"
