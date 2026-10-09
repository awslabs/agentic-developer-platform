import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import actions_broker


@pytest.mark.parametrize("operation", ["actions_dispatch", "actions_rerun", "actions_runs", "actions_run", "actions_logs"])
def test_operation_uses_fixed_signed_gateway_path(monkeypatch, capsys, operation):
    calls = []

    def request(payload, *, path):
        calls.append((payload, path))
        return {"dispatched": True}

    monkeypatch.setattr(actions_broker, "_request", request)
    monkeypatch.setattr(sys, "argv", ["actions_broker", operation])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"workflow":"deploy.yml"}'))
    actions_broker.main()
    assert calls == [({"workflow": "deploy.yml"}, "/internal/v1/agent/actions/" + operation.removeprefix("actions_"))]
    assert json.loads(capsys.readouterr().out) == {"dispatched": True}


@pytest.mark.parametrize("operation", ["../other", "actions_reset", "shell"])
def test_unknown_operation_refused_before_gateway_call(monkeypatch, operation):
    monkeypatch.setattr(sys, "argv", ["actions_broker", operation])
    with pytest.raises(SystemExit, match="unsupported Actions operation"):
        actions_broker.main()
