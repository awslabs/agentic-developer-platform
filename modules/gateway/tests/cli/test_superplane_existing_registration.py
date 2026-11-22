"""Login-backed existing-cluster registration CLI without an AWS or Kubernetes call."""

import base64
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.cli.test_pinned_packaging import INSTALL
from tests.cli.test_pinned_packaging import run as run_installer
from tests.cli.test_superplane_onboarding import TOKEN, RecordingGateway

ROOT = Path(__file__).resolve().parents[4]
CLI = ROOT / "modules/gateway/cli"
spec = importlib.util.spec_from_file_location("superplane_registration_cli_test", CLI / "adp-superplane.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

OPERATION = "00000000-0000-4000-8000-000000000001"
CONNECTION = "00000000-0000-4000-8000-000000000002"
WORKSPACE = "00000000-0000-4000-8000-000000000003"
CLUSTER = "00000000-0000-4000-8000-000000000004"
ACCOUNT = "00000000-0000-4000-8000-000000000005"
PATH = "/superplane/v1/workspaces/register-existing-cluster"
ARGS = [
    "cluster",
    "register",
    "--name",
    "external-inference",
    "--product",
    "example-product",
    "--credential-reference",
    CONNECTION,
    "--account",
    "123456789012",
    "--region",
    "us-east-1",
    "--cluster",
    "example-workload-cluster",
    "--namespace",
    "inference",
]


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    claims = base64.urlsafe_b64encode(json.dumps({"sub": "fixture-user", "custom:org_id": "fixture-org"}).encode()).decode().rstrip("=")
    monkeypatch.setattr(cli.common, "access_token", lambda: f"header.{claims}.signature")
    monkeypatch.setattr(cli.common, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli.common, "deployment_stamp", lambda: {"deployment_id": "fixture-deployment"})
    monkeypatch.setattr(cli.common, "ensure_can_mutate", Mock())
    return tmp_path


def response(operation=OPERATION, workspace=WORKSPACE):
    return {
        "operation_id": operation,
        "workspace_id": workspace,
        "cluster_id": CLUSTER,
        "cloud_account_id": ACCOUNT,
        "name": "external-inference",
        "namespace": "inference",
        "registration_status": "registered",
        "ready_for_execution": True,
        "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/example-workload-cluster",
        "product_id": "example-product",
        "project_id": "example-base-project",
        "credential_reference_id": CONNECTION,
    }


def api(reply=None):
    transport = Mock()
    transport.base = "https://gateway.example.invalid/api"
    transport.request.return_value = response() if reply is None else reply
    return transport


def test_dry_run_json_has_no_network_login_or_state(isolated, monkeypatch, capsys):
    transport = api()
    monkeypatch.setattr(cli.common, "access_token", Mock(side_effect=AssertionError("login")))
    result = cli.main([*ARGS, "--dry-run", "--json"])
    output = json.loads(capsys.readouterr().out)
    assert result == 0 and output["detail"]["performed"] == "nothing"
    assert output["detail"]["request"]["namespace"] == "inference"
    transport.request.assert_not_called()
    assert not (isolated / "superplane.json").exists()
    assert not (isolated / "superplane.json.lock").exists()


def test_success_and_replay_keep_one_operation_and_tenant_bound_receipt(isolated):
    transport = api()
    args = cli.parser().parse_args([*ARGS, "--operation-id", OPERATION, "--yes", "--json"])
    assert cli.run(args, transport)["detail"]["workspace_id"] == WORKSPACE
    assert cli.run(args, transport)["detail"]["workspace_id"] == WORKSPACE
    assert transport.request.call_count == 2
    for call in transport.request.call_args_list:
        assert call.args[:2] == ("POST", PATH)
        assert call.args[2]["operation_id"] == OPERATION
        assert "secret" not in str(call.args[2]).lower()
    receipts = cli.create_recoveries()
    assert receipts[OPERATION]["resource_id"] == WORKSPACE
    assert receipts[OPERATION]["recovery_context"]["tenant"] == "fixture-org"


def test_lost_response_retries_same_id_without_creating_another(isolated):
    transport = api()
    transport.request.side_effect = [cli.CliError("lost", "unknown_mutation_outcome", 4), response()]
    args = cli.parser().parse_args([*ARGS, "--operation-id", OPERATION, "--yes"])
    with pytest.raises(cli.CliError, match=OPERATION):
        cli.run(args, transport)
    assert cli.run(args, transport)["status"] == "ok"
    assert [call.args[2]["operation_id"] for call in transport.request.call_args_list] == [OPERATION, OPERATION]


def test_denial_keeps_same_receipt_but_never_claims_ready(isolated):
    transport = api()
    transport.request.side_effect = cli.CliError(
        "ADP returned HTTP 403 (product_access_denied)",
        "product_access_denied",
        3,
        status_code=403,
    )
    args = cli.parser().parse_args([*ARGS, "--yes"])
    with pytest.raises(cli.CliError, match="product_access_denied") as error:
        cli.run(args, transport)
    assert error.value.exit_code == 3
    assert len(cli.create_recoveries()) == 1


@pytest.mark.parametrize(
    "bad",
    [
        ["--namespace", "default"],
        ["--account", "1"],
        ["--cluster", "bad.name"],
        ["--credential-reference", "not-a-uuid"],
        ["--region", "not-a-region"],
    ],
)
def test_invalid_dry_run_rejects_locally_without_state(isolated, bad):
    options = ARGS.copy()
    options[options.index(bad[0]) + 1] = bad[1]
    args = cli.parser().parse_args([*options, "--dry-run"])
    with pytest.raises(cli.CliError):
        cli.run(args, api())
    assert not (isolated / "superplane.json").exists()
    assert not (isolated / "superplane.json.lock").exists()


def test_malformed_ready_reply_keeps_receipt_for_reconciliation(isolated):
    transport = api({**response(), "ready_for_execution": False})
    args = cli.parser().parse_args([*ARGS, "--yes", "--operation-id", OPERATION])
    with pytest.raises(cli.CliError, match="not verified"):
        cli.run(args, transport)
    assert cli.create_recoveries()[OPERATION].get("phase") is None


@pytest.mark.parametrize(
    "altered",
    [
        {"cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/other"},
        {"credential_reference_id": "00000000-0000-4000-8000-000000000009"},
        {"product_id": "other-product"},
        {"project_id": ""},
    ],
)
def test_binding_mismatch_never_completes_receipt(isolated, altered):
    transport = api({**response(), **altered})
    args = cli.parser().parse_args([*ARGS, "--yes", "--operation-id", OPERATION])
    with pytest.raises(cli.CliError, match="not verified"):
        cli.run(args, transport)
    assert cli.create_recoveries()[OPERATION].get("phase") is None


def test_explicit_project_must_match_effective_binding(isolated):
    args = cli.parser().parse_args([*ARGS, "--project", "different-project", "--yes"])
    with pytest.raises(cli.CliError, match="not verified"):
        cli.run(args, api())


@pytest.fixture
def installed_registration(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    prefix = tmp_path / "bin"
    result = run_installer(
        [str(INSTALL), "--prefix", str(prefix), "--gateway-url", "https://gw.test", "--no-path-edit"],
        home,
    )
    assert result.returncode == 0, result.stderr
    return home, prefix


def test_installed_registration_replay_and_denial(installed_registration):
    gateway = RecordingGateway()
    try:
        home, prefix = installed_registration
        store = home / ".bedrock-gateway"
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        (store / "config.json").write_text(json.dumps({"gateway_url": gateway.url + "/api"}))
        (store / "tokens.json").write_text(
            json.dumps(
                {
                    "id_token": "id",
                    "access_token": TOKEN,
                    "refresh_token": "r",
                    "expires_at": int(time.time()) + 36000,
                }
            )
        )
        (store / "tokens.json").chmod(0o600)
        environment = os.environ.copy()
        environment["HOME"] = str(home)
        for variable in ("ADP_DEPLOYMENT", "ADP_DEPLOYMENT_ID", "ADP_DEPLOYMENT_NAME", "BG_CONFIG_DIR", "ADP_HOME", "ADP_ORG"):
            environment.pop(variable, None)

        def invoke():
            return subprocess.run(
                ["bash", str(prefix / "adp"), "superplane", *ARGS, "--operation-id", OPERATION, "--yes", "--json"],
                capture_output=True,
                text=True,
                env=environment,
                timeout=30,
            )

        gateway.reply("POST", PATH, 201, lambda body: response(operation=body["operation_id"]))
        first = invoke()
        assert first.returncode == 0, first.stdout + first.stderr
        assert json.loads(first.stdout)["detail"]["workspace_id"] == WORKSPACE
        replay = invoke()
        assert replay.returncode == 0, replay.stdout + replay.stderr
        posts = [request for request in gateway.received if request["method"] == "POST" and request["path"].endswith(PATH)]
        assert len(posts) == 2
        assert all(request["body"]["operation_id"] == OPERATION for request in posts)
        assert all(request["authorization"] == "Bearer " + TOKEN for request in posts)
        gateway.reply("POST", PATH, 403, {"detail": {"code": "registration_authority_denied", "message": "Not authorized", "checks": []}})
        denied = invoke()
        assert denied.returncode != 0
        assert json.loads(denied.stdout)["status"] != "ok"
        assert "Not authorized" in denied.stdout
    finally:
        gateway.close()
