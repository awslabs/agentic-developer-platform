"""A returned deployment refusal must not become an unexplained generic 409."""

import importlib.util
import json
from pathlib import Path

import pytest

CLI = Path(__file__).parents[2] / "cli" / "adp-superplane.py"


def load():
    spec = importlib.util.spec_from_file_location("deployment_error_cli", CLI)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize("status", [409, 422])
def test_deployment_refusal_keeps_native_reason_and_failure(monkeypatch, capsys, as_json, status):
    cli = load()

    def refuse(*args):
        raise cli.CliError(
            f"ADP returned HTTP {status}.",
            "http_error",
            4,
            status_code=status,
            server_message="original operation needs a current grant",
        )

    monkeypatch.setattr(cli, "run", refuse)
    args = ["deploy", "list", "--workspace", "00000000-0000-4000-8000-000000000001"]
    if as_json:
        args += ["--json"]
    assert cli.main(args) == 4
    output = capsys.readouterr()
    if as_json:
        doc = json.loads(output.out)
        assert doc["status"] == "failed" and doc["error"]["code"] == "http_error"
        assert "original operation needs a current grant" in doc["error"]["message"]
    else:
        assert "original operation needs a current grant" in output.err + output.out


def test_deployment_reason_is_bounded_and_terminal_controls_removed(monkeypatch, capsys):
    cli = load()

    def refuse(*args):
        raise cli.CliError("Conflict", "http_error", 4, status_code=409, server_message="bad\x1b[31m\nreason " + "x" * 3000)

    monkeypatch.setattr(cli, "run", refuse)
    assert cli.main(["deploy", "list", "--json"]) == 4
    message = json.loads(capsys.readouterr().out)["error"]["message"]
    assert "\x1b" not in message and "\n" not in message and len(message) < 2100
