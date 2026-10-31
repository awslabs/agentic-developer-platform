"""Real HTTP client contracts and exact installed CLI selection fences."""

from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import qualification_well_architected_clients as clients


@pytest.fixture
def selected():
    return {"gateway_url": "https://selected.example.invalid", "token_env": "OWNER_TOKEN",
            "scope": {"tenant_id": "tenant", "product_id": "product", "project_id": "project"},
            "run_id": "selected-run", "result_id": "selected-result", "result_revision": 2,
            "qualification_clients": {"mcp_token_env": "MCP_TOKEN", "design_task_id": "later-task",
                                      "denied_token_env": "DENIED_TOKEN"}}


def transport(selected, *, changed=None):
    observed = []
    result = {"result_id": selected["result_id"], "run_id": selected["run_id"],
              "revision": selected["result_revision"], "scope": selected["scope"], "recommendations": []}
    base = "/api/v1/products/product/projects/project/services/well_architected/results/selected-result"

    def connection(case):
        def respond(request):
            observed.append((case["token_env"], request.method, request.url.path, request.content))
            if case["token_env"] == "DENIED_TOKEN":
                return httpx.Response(403 if changed == "deny-status" else 404,
                    json={"detail": {"code": "not_found"}, **({"private_count": 1} if changed == "deny-body" else {})})
            if request.url.path == "/api/v1/l5/mcp/tools/call":
                assert json.loads(request.content) == {"tool": "l5___get_result", "arguments": {
                    "product_id": "product", "project_id": "project", "service_id": "well_architected",
                    "result_id": "selected-result"}}
                return httpx.Response(200, json={"structuredContent": {"http_status": 200,
                    "data": {**result, **({"revision": 3} if changed == "mcp-revision" else {})}}})
            if request.url.path == base:
                return httpx.Response(200, json={**result, **({"run_id": "foreign"} if changed == "result" else {})})
            if request.url.path == base + "/publication-status":
                return httpx.Response(200, json={"result_id": "foreign" if changed == "publication" else result["result_id"],
                    "revision": 2, "consumers": []})
            if request.url.path in {base + "/design-usage", base + "/design-usage/later-task"}:
                return httpx.Response(200, json={"result": {**result, **({"revision": 1} if changed == "usage" else {})},
                    "citation": {"result_id": result["result_id"]}, "retrieval_receipt": {"task_id": "later-task"},
                    "usage_receipt": {"task_id": "later-task"}})
            pytest.fail("unselected request: " + str(request.url))

        return httpx.Client(base_url=case["gateway_url"], transport=httpx.MockTransport(respond))

    return connection, observed


@pytest.mark.parametrize("read_only", [True, False])
def test_actual_http_contract_retains_same_revision_and_emission_does_not_repeat_usage(selected, read_only):
    connection, requests = transport(selected)
    report = clients.collect(selected, connection, read_only=read_only)
    assert set(report["clients"]) == {"api", "mcp"}
    assert len(set(report["clients"].values())) == 1
    assert report["usage"]["task_id"] == "later-task"
    assert report["denial"] == {"status": 404, "derived_content_bytes": 0}
    usage = [item for item in requests if "/design-usage" in item[2]]
    assert len(usage) == 1 and usage[0][1] == ("GET" if read_only else "POST")
    assert not any("runs" in item[2] or "binding-operations" in item[2] for item in requests)


@pytest.mark.parametrize("changed", ["result", "publication", "usage", "mcp-revision", "deny-status", "deny-body"])
def test_foreign_changed_or_leaky_client_responses_never_count_as_parity(selected, changed):
    connection, _ = transport(selected, changed=changed)
    with pytest.raises(ValueError):
        clients.collect(selected, connection, read_only=True)


@pytest.fixture
def installed_cli(tmp_path):
    directory = tmp_path.resolve()
    home = directory / "selected-home"
    home.mkdir(mode=0o700)
    pins = {}
    for name in ("adp", "adp_deployments.py", "adp-service.py", "adp_common.py", "bg-cognito-auth.sh"):
        path = directory / name
        path.write_text("# selected installed client " + name)
        path.chmod(0o700 if name == "adp" else 0o600)
        pins[name] = sha256(path.read_bytes()).hexdigest()
    return {"executable": str(directory / "adp"), "files_sha256": pins,
            "adp_home": str(home), "deployment": "selected"}


@pytest.mark.parametrize("wrong_url", [False, True])
def test_cli_resolves_selected_deployment_before_reading_result(selected, installed_cli, monkeypatch, wrong_url):
    calls = []
    monkeypatch.setenv("ADP_GATEWAY_URL", "https://foreign.invalid")
    monkeypatch.setenv("BASH_ENV", "/foreign/script")

    def run(command, **options):
        calls.append(command)
        assert options["env"]["ADP_HOME"] == installed_cli["adp_home"]
        assert "ADP_GATEWAY_URL" not in options["env"] and "BASH_ENV" not in options["env"]
        if len(calls) == 1:
            value = {"deployment": "selected", "gateway_url": ("https://foreign.invalid" if wrong_url else selected["gateway_url"]) + "/api"}
        else:
            assert command[1:] == ["--deployment", "selected", "service", "result", "show", "--service", "well_architected",
                "--product", "product", "--project", "project", "--result-id", "selected-result", "--json"]
            value = {"status": "ok", "detail": {"result_id": "selected-result"}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(value).encode())

    if wrong_url:
        with pytest.raises(ValueError, match="another gateway"):
            clients.cli_result(selected, installed_cli, run=run)
        assert len(calls) == 1
    else:
        assert clients.cli_result(selected, installed_cli, run=run) == {"result_id": "selected-result"}
        assert len(calls) == 2


@pytest.mark.parametrize("change", ["pin", "writable", "symlink", "private_home", "unselected_helper"])
def test_untrusted_cli_selection_fails_before_any_execution(selected, installed_cli, change):
    path = Path(installed_cli["executable"]).with_name("adp_common.py")
    if change == "pin":
        path.write_text("changed helper")
    elif change == "writable":
        path.chmod(0o666)
    elif change == "symlink":
        target = path.with_name("target")
        path.rename(target)
        path.symlink_to(target)
    elif change == "unselected_helper":
        installed_cli["files_sha256"].pop("adp_common.py")
    else:
        Path(installed_cli["adp_home"]).chmod(0o755)
    with pytest.raises(ValueError):
        clients.cli_result(selected, installed_cli, run=lambda *args, **kwargs: pytest.fail("untrusted client must not execute"))
