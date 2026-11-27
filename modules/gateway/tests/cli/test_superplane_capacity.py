"""Hosted capacity choices use the same original run, without human login."""

import base64
import io
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from tests.cli.test_superplane_contract import cli, domain_app_importable

WORKSPACE = "00000000-0000-4000-8000-000000000001"
PARENT = "00000000-0000-4000-8000-000000000002"
APPROVAL = "00000000-0000-4000-8000-000000000003"
OPERATION = "00000000-0000-4000-8000-000000000004"


def child():
    return {
        "operation_id": OPERATION,
        "name": "fixture-child",
        "model_name": "fixture/model",
        "profile_id": "installed-profile",
        "execution_mode": "issue-agent",
        "planning": {"status": "planned-not-submitted", "task": {}, "operation": {}, "model_requirements": {}, "sizing": {}},
    }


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
        initial = {"request_id": PARENT} if action in {"preview", "create"} else child() if action == "allocate" else {}
        document = {**initial, **overrides}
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
        request.full_url.removeprefix("http://127.0.0.1:12345").replace(WORKSPACE, "{workspace_id}").replace(PARENT, "{capacity_request_id}")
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
    result = cli.run(cli.parser().parse_args(arguments(tmp_path, "allocate") + ["--dry-run"]), None)
    assert result["detail"]["server_validated"] is False
    assert result["detail"]["validation"] == "local-child-shape-only"
    assert result["detail"]["request"]["planning"] == "<contents omitted>"
    assert result["detail"]["performed"] == "nothing"
    assert captured == []


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("fault", ["parent", "missing_planning", "bad_planning", "missing_operation", "wrong_execution"])
def test_malformed_child_is_rejected_before_dry_run_or_submission(hosted, tmp_path, dry_run, fault):
    captured, _ = hosted
    argv = arguments(tmp_path, "allocate")
    value = child()
    if fault == "parent":
        value = {"request_id": PARENT, "node_count": 1, "model_options": {"model_name": "fixture/model"}}
    elif fault == "missing_planning":
        value.pop("planning")
    elif fault == "bad_planning":
        value["planning"]["status"] = "submitted"
    elif fault == "missing_operation":
        value.pop("operation_id")
    else:
        value["execution_mode"] = "other"
    (tmp_path / "request.json").write_text(json.dumps(value))
    with pytest.raises(cli.CliError) as error:
        cli.run(cli.parser().parse_args(argv + (["--dry-run"] if dry_run else [])), None)
    assert error.value.code in {"invalid_capacity_request", "invalid_deployment_handoff"}
    assert "administrator" not in str(error.value)
    assert captured == []


def construction_arguments(tmp_path, *, model="fixture/model", profile="installed-profile"):
    handoff = child()["planning"]
    handoff["operation"] = {"fixture": "retain original handoff"}
    path = tmp_path / "handoff.json"
    path.write_text(json.dumps(handoff))
    return [
        "capacity",
        "allocate",
        "--workspace",
        WORKSPACE,
        "--id",
        PARENT,
        "--name",
        "fixture-child",
        "--model",
        model,
        "--profile-id",
        profile,
        "--operation-id",
        OPERATION,
        "--handoff-file",
        str(path),
        "--execution-mode",
        "issue-agent",
        "--precision",
        "bf16",
        "--replicas",
        "2",
        "--gpu-per-replica",
        "2",
        "--tensor-parallel-size",
        "2",
        "--max-model-len",
        "4096",
        "--namespace",
        "registered-serving",
        "--yes",
    ], handoff


@pytest.mark.parametrize("model,profile", [("fixture/model-a", "aws-profile"), ("fixture/model-b", "nebius-profile")])
def test_constructor_emits_real_native_child_schema_and_original_identity(hosted, tmp_path, model, profile):
    captured, _ = hosted
    argv, handoff = construction_arguments(tmp_path, model=model, profile=profile)
    cli.run(cli.parser().parse_args(argv), None)
    assert len(captured) == 1
    body = json.loads(captured[0].data)
    with domain_app_importable():
        from app.schemas.capacity_request import CapacityAllocationRequest

        native = CapacityAllocationRequest.model_validate(body)
    assert str(native.operation_id) == OPERATION
    assert native.planning == handoff
    assert native.product_run_id == "original-run"
    assert native.model_name == model and native.profile_id == profile
    assert native.replicas == native.gpu_per_replica == native.tensor_parallel_size == 2
    assert native.expected_namespace == "registered-serving"
    assert native.max_model_len == 4096 and native.precision == "bf16"
    assert native.execution_mode == "issue-agent"
    assert "request_id" not in body and "approval_id" not in body and "plan_revision" not in body


def test_constructor_refuses_mixed_file_inputs_and_foreign_run(hosted, tmp_path):
    captured, _ = hosted
    argv, _ = construction_arguments(tmp_path)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(child()))
    with pytest.raises(cli.CliError, match="do not mix"):
        cli.run(cli.parser().parse_args(argv + ["--request-file", str(path)]), None)
    with pytest.raises(cli.CliError, match="another issue run"):
        cli.run(cli.parser().parse_args(argv + ["--product-run-id", "foreign"]), None)
    assert captured == []


@pytest.mark.parametrize("flag", ["--operation-id", "--handoff-file", "--model", "--profile-id", "--execution-mode"])
def test_constructor_requires_explicit_child_inputs(hosted, tmp_path, flag):
    captured, _ = hosted
    argv, _ = construction_arguments(tmp_path)
    index = argv.index(flag)
    del argv[index : index + 2]
    with pytest.raises(cli.CliError, match=flag):
        cli.run(cli.parser().parse_args(argv + ["--dry-run"]), None)
    assert captured == []


@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize(
    "reason",
    [
        None,
        "deployment must name its authenticated issue run and planning handoff",
        "bad\x1b[31m\nreason " + "x" * 3000,
    ],
)
def test_real_forbidden_response_preserves_reason_without_inventing_admin_requirement(hosted, tmp_path, monkeypatch, capsys, as_json, reason):
    class Refused:
        def open(self, request, **kwargs):
            raise HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(json.dumps({"detail": reason}).encode()))

    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *args: Refused())
    argv = arguments(tmp_path, "allocate") + (["--json"] if as_json else [])
    assert cli.main(argv) == 3
    output = capsys.readouterr()
    if as_json:
        result = json.loads(output.out)
        assert result["status"] == "failed" and result["error"]["code"] == "http_error"
        message = result["error"]["message"]
    else:
        message = output.err + output.out
    assert "HTTP 403" in message and "administrator" not in message
    assert "\x1b" not in message and len(message) < 2200
    if reason:
        assert "Server reason:" in message
        assert ("planning handoff" if reason.startswith("deployment") else "reason") in message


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
