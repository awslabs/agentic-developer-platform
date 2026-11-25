"""Hosted capacity choices use the same original run, without human login."""

import base64
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.cli.test_superplane_contract import cli

WORKSPACE = "00000000-0000-4000-8000-000000000001"
PARENT = "00000000-0000-4000-8000-000000000002"
APPROVAL = "00000000-0000-4000-8000-000000000003"


@pytest.fixture
def hosted(monkeypatch, tmp_path):
    credential = tmp_path / "run"
    claims = base64.urlsafe_b64encode(b'{"invocation_id":"original-run"}').decode().rstrip("=")
    credential.write_text("header." + claims + ".signature")
    monkeypatch.setenv("ADP_RUN_CREDENTIAL_FILE", str(credential))
    monkeypatch.setenv("SIGV4_PROXY_PORT", "12345")
    monkeypatch.setenv("SIGV4_PROXY_TARGET", "https://gateway.example.invalid/api/agent")
    login = Mock(side_effect=AssertionError("No human credentials in a hosted request"))
    monkeypatch.setattr(cli.common, "access_token", login)
    monkeypatch.setattr(cli.common, "owner_session", login)
    captured = []
    response_document = {"capacity_request_id": PARENT}

    class Opener:
        def open(self, request, **kwargs):
            captured.append(request)
            response = io.BytesIO(json.dumps(response_document).encode())
            response.headers = {}
            response.status = 200
            return response

    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *args: Opener())
    yield captured, response_document
    login.assert_not_called()


def arguments(tmp_path, action, **overrides):
    argv = ["capacity", action, "--workspace", WORKSPACE]
    if action in {"preview", "create", "allocate", "receipt"}:
        document = {"request_id": PARENT, **overrides} if action in {"preview", "create"} else overrides
        path = tmp_path / "request.json"
        path.write_text(json.dumps(document))
        argv += ["--request-file", str(path), "--yes"]
    if action in {"status", "workload", "allocate", "receipt"}:
        argv += ["--id", PARENT]
    if action == "create":
        argv += ["--approval-id", APPROVAL, "--plan-revision", "a" * 64]
    return argv


@pytest.mark.parametrize(
    "action,suffix,method",
    [
        ("preview", "/preview", "POST"),
        ("create", "", "POST"),
        ("allocate", "/" + PARENT + "/allocations", "POST"),
        ("receipt", "/" + PARENT + "/workload-receipt", "POST"),
        ("status", "/" + PARENT, "GET"),
        ("workload", "/" + PARENT + "/workload", "GET"),
    ],
)
def test_capacity_original_run_transport(hosted, tmp_path, action, suffix, method):
    captured, _ = hosted
    result = cli.run(cli.parser().parse_args(arguments(tmp_path, action)), None)
    assert result["detail"]["capacity_request_id"] == PARENT
    assert len(captured) == 1
    request = captured[0]
    assert request.method == method
    assert request.full_url == f"http://127.0.0.1:12345/superplane/v1/workspaces/{WORKSPACE}/capacity-requests" + suffix
    manifest = json.loads((Path(cli.__file__).with_name("command-manifest.json")).read_text())
    row = next(row for row in manifest["commands"] if row["command"] == "adp superplane capacity " + action)
    assert row["request"]["methods"] == [request.method]
    path_template = (
        request.full_url.removeprefix("http://127.0.0.1:12345")
        .replace(WORKSPACE, "{workspace_id}").replace(PARENT, "{capacity_request_id}")
    )
    assert row["request"]["paths"] == [path_template]
    assert not request.has_header("Authorization")
    if method == "POST":
        body = json.loads(request.data)
        assert body["product_run_id"] == "original-run"
        if action == "create":
            assert body["approval_id"] == APPROVAL
            assert body["plan_revision"] == "a" * 64
        elif action == "allocate":
            assert "approval_id" not in body
    else:
        assert request.data is None


@pytest.mark.parametrize("action", ["preview", "create", "allocate", "receipt"])
def test_foreign_issue_run_refuses_before_request(hosted, tmp_path, action):
    captured, _ = hosted
    with pytest.raises(cli.CliError, match="another issue run"):
        cli.run(cli.parser().parse_args(arguments(tmp_path, action, product_run_id="foreign")), None)
    assert captured == []


def test_child_cannot_supply_an_approval(hosted, tmp_path):
    captured, _ = hosted
    with pytest.raises(cli.CliError, match="derived"):
        cli.run(cli.parser().parse_args(arguments(tmp_path, "allocate", approval_id=APPROVAL)), None)
    assert captured == []


def test_capacity_dry_run_does_not_post(hosted, tmp_path):
    captured, _ = hosted
    cli.run(cli.parser().parse_args(arguments(tmp_path, "allocate") + ["--dry-run"]), None)
    assert captured == []


def test_foreign_parent_response_is_not_success(hosted, tmp_path):
    _, response = hosted
    response["capacity_request_id"] = APPROVAL
    with pytest.raises(cli.CliError, match="different request"):
        cli.run(cli.parser().parse_args(arguments(tmp_path, "status")), None)


@pytest.mark.parametrize(
    "method,suffix",
    [
        ("POST", "/" + PARENT + "/approval"),
        ("POST", "/" + PARENT + "/workload"),
        ("GET", "/" + PARENT + "?workspace=foreign"),
        ("DELETE", "/" + PARENT),
    ],
)
def test_hosted_capacity_route_scope(method, suffix):
    api = object.__new__(cli.IssueRunApi)
    with pytest.raises(cli.CliError):
        api.request(method, f"/superplane/v1/workspaces/{WORKSPACE}/capacity-requests" + suffix)


def test_capacity_json_rejects_nonobject_and_symlink(tmp_path):
    path = tmp_path / "request.json"
    path.write_text("[]")
    with pytest.raises(cli.CliError):
        cli.capacity_request_document(path)
    path.write_text("{}")
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(cli.CliError):
        cli.capacity_request_document(link)


def test_capacity_request_uuid_is_canonicalized(hosted, tmp_path):
    captured, response = hosted
    request_id = "ABCDEFAB-1234-4000-8000-ABCDEFABCDEF"
    response["capacity_request_id"] = request_id.lower()
    result = cli.run(cli.parser().parse_args(arguments(tmp_path, "preview", request_id=request_id)), None)
    assert json.loads(captured[0].data)["request_id"] == request_id.lower()
    assert result["detail"]["capacity_request_id"] == request_id.lower()
