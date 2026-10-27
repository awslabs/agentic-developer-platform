"""A fresh installed CLI must send Codex requests through its tenant proxy."""

import base64
import json
import os
import signal
import subprocess
import sys
import tomllib

import pytest


def _access_token() -> str:
    def encode(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode({'sub': 'first-user', 'username': 'test-admin'})}.signature"


@pytest.mark.parametrize("setup_first", [True, False])
def test_first_install_launch_pins_the_active_tenant_proxy(install_script, adp_home, mock_gateway, tmp_path, setup_first):
    """Install all helpers, sign in, then make a real request through the proxy.

    The Codex stand-in reads the saved TOML plus the launcher's actual -c
    overrides. It refuses to contact any port except this test's published
    proxy, so the regression cannot hit an operator's listener on port 9191.
    """
    token = _access_token()
    mock_gateway.set_response(
        "/api/auth/cli/password",
        200,
        {
            "access_token": token,
            "id_token": "test-id-token",
            "refresh_token": "test-refresh-token",
            "expires_in": 3600,
            "client_id": "cli-client",
            "user_pool_id": "test-pool",
            "region": "us-east-1",
        },
    )
    mock_gateway.set_response("/api/auth/cli/admin-session", 200, {"verified": True, "role": "platform_admin"})
    mock_gateway.set_response("/api/workspaces", 200, {"items": [{"org_id": "first-tenant", "name": "First tenant"}]})
    mock_gateway.set_response(
        "/api/workspaces/context",
        200,
        {"tenant_id": "first-tenant", "identity": "first-user", "context_token": "signed.tenant.lease", "membership_id": "first-membership"},
    )
    mock_gateway.set_response("/api/openai/v1/responses", 200, {"output_text": "CODEX_PROXY_ROUTE_OK"})

    tools = tmp_path / "tools"
    tools.mkdir()
    codex = tools / "codex"
    codex.write_text(
        f"#!{sys.executable}\n"
        + """import json, os, sys, tomllib, urllib.request
from pathlib import Path

home = Path.home()
config = tomllib.loads((home / ".codex/config.toml").read_text())
def merge(target, incoming):
    for key, value in incoming.items():
        if isinstance(value, dict):
            merge(target.setdefault(key, {}), value)
        else:
            target[key] = value

args = iter(sys.argv[1:])
forwarded = []
for arg in args:
    if arg == "-c":
        merge(config, tomllib.loads(next(args)))
    else:
        forwarded.append(arg)
provider = config.get("model_providers", {}).get(config.get("model_provider"), {})
base = provider.get("base_url")
records = list(home.rglob("proxy.json"))
assert len(records) == 1
identity = json.loads(records[0].read_text())
expected = f"http://127.0.0.1:{identity['port']}/openai/v1"
record = {"base_url": base, "proxy_port": identity["port"], "forwarded": forwarded,
          "deployment_source": os.environ.get("ADP_DEPLOYMENT_SOURCE"),
          "tenant": os.environ.get("ADP_TENANT_ID")}
Path(os.environ["CODEX_TEST_RECORD"]).write_text(json.dumps(record))
assert base == expected, "Codex was not pointed at this launcher's active proxy"
assert provider["wire_api"] == "responses"
request = urllib.request.Request(
    base + "/responses", data=json.dumps({"model": "test-model", "input": "probe"}).encode(),
    headers={"Content-Type": "application/json", "Authorization": "Bearer " + os.environ[provider["env_key"]]},
)
with urllib.request.urlopen(request, timeout=10) as response:
    print(response.read().decode())
"""
    )
    codex.chmod(0o755)
    prefix = adp_home / ".adp/bin"
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("ADP_", "BG_", "AWS_", "ANTHROPIC_", "CLAUDE_CODE_", "OPENAI_"))
    }
    environment.update(HOME=str(adp_home), PATH=f"{tools}:{os.environ['PATH']}", CODEX_TEST_RECORD=str(tmp_path / "codex.json"))

    def run(args, input=None):
        return subprocess.run(args, input=input, capture_output=True, text=True, env=environment, timeout=40)

    try:
        installed = run(["sh", str(install_script), "--prefix", str(prefix), "--no-path-edit", "--gateway-url", mock_gateway.url + "/api"])
        assert installed.returncode == 0, installed.stderr
        adp = str(prefix / "adp")
        login = run([adp, "admin", "login", "--credentials-stdin", "--json"], json.dumps({"username": "test-admin", "password": "test-password"}))
        assert login.returncode == 0, login.stderr + login.stdout
        config_file = adp_home / ".codex/config.toml"
        if setup_first:
            setup = run([adp, "codex", "setup"])
            assert setup.returncode == 0, setup.stderr
            saved = tomllib.loads(config_file.read_text())
            assert saved["model_providers"]["adp-gateway"]["base_url"] == "http://127.0.0.1:9191/openai/v1"

        result = run([adp, "codex", "exec", "--skip-git-repo-check", "Return a short reply"])
        assert result.returncode == 0, result.stderr + result.stdout
        assert "CODEX_PROXY_ROUTE_OK" in result.stdout
        observed = json.loads((tmp_path / "codex.json").read_text())
        assert observed["deployment_source"] == "legacy"
        assert observed["tenant"] == "first-tenant"
        assert observed["proxy_port"] != 9191
        assert observed["forwarded"] == ["exec", "--skip-git-repo-check", "Return a short reply"]
        requests = [request for request in mock_gateway.requests if request["path"] == "/api/openai/v1/responses"]
        assert len(requests) == 1
        assert requests[0]["headers"]["Authorization"] == "Bearer adpctx1~signed.tenant.lease~" + token
        assert not (adp_home / ".adp/deployments.json").exists(), "the test must remain a first-time single-deployment installation"
        if setup_first:
            after = tomllib.loads(config_file.read_text())
            assert after["model_providers"] == saved["model_providers"], "launch must not rewrite the saved provider to a transient port"
    finally:
        for pidfile in adp_home.rglob("proxy.pid"):
            try:
                os.kill(int(pidfile.read_text()), signal.SIGTERM)
            except (ProcessLookupError, ValueError):
                pass
