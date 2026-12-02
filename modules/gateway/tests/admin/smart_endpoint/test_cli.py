"""CLI toggles send exact admissions and print the stored status response."""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

CLI = Path(__file__).parents[3] / "cli"
sys.path.insert(0, str(CLI))
spec = importlib.util.spec_from_file_location("smart_endpoint_admin_cli", CLI / "adp-admin.py")
admin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(admin)


@pytest.mark.parametrize("action", ["enable", "disable"])
def test_cli_admits_with_fresh_idempotency_key(monkeypatch, capsys, action):
    requests = []
    checked = []

    def request(method, path, body=None, **kwargs):
        requests.append((method, path, body, kwargs))
        return {"id": "operation-1", "action": action, "status": "pending"}

    monkeypatch.setattr(admin.common, "Api", lambda: SimpleNamespace(request=request))
    monkeypatch.setattr(admin.common, "ensure_can_mutate", lambda operation, **kwargs: checked.append(operation))
    assert admin.main(["smart-endpoint", action, "--json"]) == 0
    assert admin.main(["smart-endpoint", action, "--json"]) == 0
    assert checked == ["smart_endpoint.write"] * 2
    assert len(requests) == 2
    for method, path, body, kwargs in requests:
        assert (method, path, body) == ("POST", "/admin/smart-endpoint/operations", {"action": action})
        UUID(kwargs["extra_headers"]["Idempotency-Key"])
    assert requests[0][3]["extra_headers"]["Idempotency-Key"] != requests[1][3]["extra_headers"]["Idempotency-Key"]
    assert [json.loads(line)["detail"]["status"] for line in capsys.readouterr().out.splitlines()] == ["pending", "pending"]


def test_cli_status_reads_and_prints_state(monkeypatch, capsys):
    requests = []

    def request(method, path, body=None, **kwargs):
        requests.append((method, path, body, kwargs))
        return {"desired": "enabled", "observed": "disabled", "active_operation_id": "operation-1", "events": []}

    monkeypatch.setattr(admin.common, "Api", lambda: SimpleNamespace(request=request))
    assert admin.main(["smart-endpoint", "status", "--json"]) == 0
    assert requests == [("GET", "/admin/smart-endpoint", None, {})]
    assert json.loads(capsys.readouterr().out)["detail"]["observed"] == "disabled"
