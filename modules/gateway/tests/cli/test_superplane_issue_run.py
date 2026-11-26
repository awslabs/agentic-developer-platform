"""The selected issue CLI reaches the signing proxy without a human session."""

import io
import json
from unittest.mock import Mock

import pytest

from tests.cli.test_superplane_contract import cli


def test_namespace_kubeconfig_uses_only_original_issue_transport(monkeypatch):
    api = object.__new__(cli.IssueRunApi)
    api.run_id = "original-run"
    request = Mock(return_value={"kubeconfig": "private"})
    monkeypatch.setattr(cli.Api, "request", request)
    path = "/superplane/v1/workspaces/00000000-0000-4000-8000-000000000001/kubeconfig"
    assert api.request("POST", path, {"product_run_id": "original-run"}) == {"kubeconfig": "private"}
    request.assert_called_once_with("POST", path, {"product_run_id": "original-run"}, authenticated=False, timeout=120)
    with pytest.raises(cli.CliError):
        api.request("POST", path, {"product_run_id": "another-run"})
    with pytest.raises(cli.CliError):
        api.request("POST", path, {"product_run_id": "original-run", "role_arn": "other"})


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


@pytest.mark.parametrize(
    "action", [None, "launch", "down", "wireguard-node-0", "wireguard-gateway-0", "join-node-0", "finalize-node-0", "cleanup-node-1"]
)
def test_direct_action_and_observation_use_original_worker(monkeypatch, tmp_path, action):
    import base64

    credential = tmp_path / "run"
    claims = base64.urlsafe_b64encode(b'{"invocation_id":"original-run"}').decode().rstrip("=")
    credential.write_text("header." + claims + ".signature")
    monkeypatch.setenv("ADP_RUN_CREDENTIAL_FILE", str(credential))
    monkeypatch.setenv("SIGV4_PROXY_PORT", "12345")
    monkeypatch.setenv("SIGV4_PROXY_TARGET", "https://gateway.example.invalid/api/agent")
    session = Mock(side_effect=AssertionError("no human session fallback"))
    monkeypatch.setattr(cli, "SessionApi", session)
    captured = []
    deployment = "00000000-0000-4000-8000-000000000002"

    class Opener:
        def open(self, request, **kwargs):
            captured.append(request)
            response = io.BytesIO(json.dumps({"deployment_id": deployment, "status": "pending"}).encode())
            response.headers = {}
            response.status = 200
            return response

    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *args: Opener())
    argv = ["deploy", "execution", "--workspace", "00000000-0000-4000-8000-000000000001", "--id", deployment]
    if action:
        argv += ["--action", action, "--yes"]
    cli.run(cli.parser().parse_args(argv), None)
    assert len(captured) == 1
    assert captured[0].method == ("POST" if action else "GET")
    assert captured[0].full_url.endswith("/deployments/" + deployment + "/execution")
    assert not captured[0].has_header("Authorization")
    if action:
        assert json.loads(captured[0].data) == {"action": action}
    session.assert_not_called()


def test_direct_transport_never_allows_approval_or_arbitrary_provider_routes():
    api = object.__new__(cli.IssueRunApi)
    for method, path in (
        ("POST", "/superplane/v1/operation-approvals"),
        ("POST", "/launch"),
        ("POST", "/superplane/v1/workspaces/00000000-0000-4000-8000-000000000001/batch-profiles"),
        ("GET", "/superplane/v1/workspaces/00000000-0000-4000-8000-000000000001/deployment-profiles?workspace=other"),
        (
            "GET",
            "/superplane/v1/workspaces/00000000-0000-4000-8000-000000000001/deployments/00000000-0000-4000-8000-000000000002/execution?other=target",
        ),
    ):
        with pytest.raises(cli.CliError):
            api.request(method, path)


def test_cuda_batch_uses_existing_batch_route_without_serving_fields(monkeypatch, tmp_path):
    monkeypatch.setenv("ADP_AGENT_AUTHORITY_ENABLED", "true")
    monkeypatch.setattr(cli.IssueRunApi, "__init__", lambda self: setattr(self, "run_id", "original-run"))
    captured = []

    def request(self, method, path, body=None, **kwargs):
        captured.append((method, path, body))
        return {"job_id": "00000000-0000-4000-8000-000000000002", "status": "pending"}

    monkeypatch.setattr(cli.IssueRunApi, "request", request)
    options = {"image": "cuda@sha256:" + "a" * 64, "command": ["nvidia-smi"], "args": [], "gpu_count": 1, "cpu": "1000m", "memory": "2Gi"}
    options_file = tmp_path / "batch.json"
    options_file.write_text(json.dumps(options))
    handoff = tmp_path / "handoff.json"
    handoff.write_text(json.dumps({"status": "planned-not-submitted", "task": {}, "operation": {}}))
    args = cli.parser().parse_args(
        [
            "deploy",
            "create",
            "--workload-kind",
            "batch",
            "--batch-options-file",
            str(options_file),
            "--execution-mode",
            "issue-agent",
            "--handoff-file",
            str(handoff),
            "--workspace",
            "00000000-0000-4000-8000-000000000001",
            "--name",
            "cuda-test",
            "--operation-id",
            "00000000-0000-4000-8000-000000000002",
            "--profile-id",
            "cuda-profile",
            "--approval-id",
            "00000000-0000-4000-8000-000000000003",
            "--plan-revision",
            "a" * 64,
            "--yes",
        ]
    )
    cli.run(args, None)
    assert len(captured) == 1
    method, path, body = captured[0]
    assert method == "POST" and path.endswith("/batch-jobs")
    assert body["batch_options"] == options
    assert body["execution_mode"] == "issue-agent"
    assert body["product_run_id"] == "original-run"
    assert not ({"model_name", "precision", "replicas", "serving_framework"} & body.keys())


def test_namespace_export_deadline_reaches_issue_proxy_without_auth_override(monkeypatch):
    api = object.__new__(cli.IssueRunApi)
    api.run_id = "original-run"
    api.base = "http://127.0.0.1:12345"
    api.binding = None
    calls = []

    class Opener:
        def open(self, request, *, timeout):
            calls.append((request, timeout))
            response = io.BytesIO(b'{"kubeconfig":"private"}')
            response.headers = {}
            response.status = 200
            return response

    api.opener = Opener()
    monkeypatch.setattr(cli.common, "access_token", Mock(side_effect=AssertionError("No owner token")))
    path = "/superplane/v1/workspaces/00000000-0000-4000-8000-000000000001/kubeconfig"
    assert api.request(
        "POST",
        path,
        {"product_run_id": "original-run"},
        timeout=3.25,
        authenticated=True,
        token="foreign",
        extra_headers={"Authorization": "foreign"},
    ) == {"kubeconfig": "private"}
    request, timeout = calls[0]
    assert timeout == 3.25
    assert request.full_url == api.base + path
    assert not request.has_header("Authorization")
    assert json.loads(request.data) == {"product_run_id": "original-run"}
