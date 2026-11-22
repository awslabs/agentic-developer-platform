"""The selected issue CLI reaches the signing proxy without a human session."""

import io
import json
from unittest.mock import Mock

import pytest

from tests.cli.test_superplane_contract import cli


@pytest.mark.parametrize("supplied", [None, "actual-run", "foreign-run"])
def test_issue_create_derives_original_invocation_and_never_logs_in(monkeypatch, tmp_path, supplied):
    import base64

    credential = tmp_path / "run-credential"
    claims = base64.urlsafe_b64encode(json.dumps({"invocation_id": "actual-run"}).encode()).decode().rstrip("=")
    credential.write_text("header." + claims + ".signature")
    handoff = tmp_path / "plan.json"
    handoff.write_text(json.dumps({"status": "planned-not-submitted", "task": {}, "model_requirements": {}, "sizing": {}, "operation": {}}))
    monkeypatch.setenv("ADP_RUN_CREDENTIAL_FILE", str(credential))
    monkeypatch.setenv("SIGV4_PROXY_PORT", "12345")
    monkeypatch.setenv("SIGV4_PROXY_TARGET", "https://gateway.example.invalid/api/agent")
    login = Mock(side_effect=AssertionError("no human login or owner-session exchange"))
    monkeypatch.setattr(cli.common, "access_token", login)
    monkeypatch.setattr(cli.common, "owner_session", login)
    monkeypatch.setattr(cli.common, "read_state", login)
    captured = []

    class Opener:
        def open(self, request, **kwargs):
            captured.append(request)
            response = io.BytesIO(b'{"operation_id":"original","status":"pending"}')
            response.headers = {}
            response.status = 200
            return response

    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *args: Opener())
    argv = [
        "deploy",
        "create",
        "--workspace",
        "00000000-0000-4000-8000-000000000001",
        "--operation-id",
        "00000000-0000-4000-8000-000000000002",
        "--approval-id",
        "00000000-0000-4000-8000-000000000003",
        "--plan-revision",
        "a" * 64,
        "--profile-id",
        "approved",
        "--name",
        "model",
        "--model",
        "fixture/model",
        "--handoff-file",
        str(handoff),
        "--yes",
    ]
    if supplied:
        argv += ["--product-run-id", supplied]
    args = cli.parser().parse_args(argv)
    if supplied == "foreign-run":
        with pytest.raises(cli.CliError):
            cli.run(args, None)
        assert not captured
    else:
        cli.run(args, None)
        assert len(captured) == 1
        assert captured[0].full_url == "http://127.0.0.1:12345/superplane/v1/workspaces/00000000-0000-4000-8000-000000000001/deployments"
        assert not captured[0].has_header("Authorization")
        assert json.loads(captured[0].data)["product_run_id"] == "actual-run"
    login.assert_not_called()


def test_protected_worker_missing_transport_never_uses_human_session(monkeypatch):
    monkeypatch.setenv("ADP_AGENT_AUTHORITY_ENABLED", "true")
    monkeypatch.delenv("ADP_RUN_CREDENTIAL_FILE", raising=False)
    session = Mock(side_effect=AssertionError("no human session fallback"))
    monkeypatch.setattr(cli, "SessionApi", session)
    from types import SimpleNamespace

    with pytest.raises(cli.CliError, match="no human login fallback"):
        cli.run(SimpleNamespace(command="deploy", subcommand="create"), None)
    session.assert_not_called()
