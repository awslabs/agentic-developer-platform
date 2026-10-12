import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_recovery import CALL, Gateway, Provider

from tools_facade.server import create_app


@pytest.fixture
def shim_client(tmp_path, monkeypatch):
    cli = Path(__file__).resolve().parents[3] / "gateway/cli"
    monkeypatch.syspath_prepend(str(cli))
    spec = importlib.util.spec_from_file_location("adp_mcp", cli / "adp-mcp.py")
    shim = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shim)
    monkeypatch.setenv("BG_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("ADP_DEPLOYMENT_ID", "test-deployment")
    monkeypatch.delenv("SIGV4_PROXY_TARGET", raising=False)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"gateway_url": "https://gateway.example.invalid/api"}))
    identity = {"sub": "person-one", "iss": "https://login.example.invalid", "org_id": "tenant-one", "iat": 1}

    def token():
        payload = shim.base64.urlsafe_b64encode(json.dumps(identity).encode()).decode().rstrip("=")
        return f"test.{payload}.signature"

    monkeypatch.setattr(shim.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=token()))

    class TokenGateway(Gateway):
        async def recover(self, tool, headers):
            from adp_common import _jwt_claims

            claims = _jwt_claims(headers["authorization"].removeprefix("Bearer "))
            self.owner = claims["sub"]
            self.tenant = claims["org_id"]
            return await super().recover(tool, {"authorization": "Bearer original"})

    gateway, provider = TokenGateway(), Provider()
    client = TestClient(create_app(gateway=gateway, agentcore=provider))
    transport = SimpleNamespace(drop=True, requests=[], saved=[])

    def open_request(request, timeout):
        transport.requests.append(request)
        if request.get_method() == "POST":
            transport.saved.append(shim.load_operation(CALL["request_id"]))
        response = client.request(
            request.get_method(), request.full_url, content=request.data, headers=dict(request.header_items()),
        )
        assert response.status_code == 200, response.text
        if transport.drop:
            transport.drop = False
            raise OSError("response lost after provider completed")
        return io.BytesIO(response.content)

    monkeypatch.setattr(shim, "build_opener", lambda *args: SimpleNamespace(open=open_request))
    return shim, identity, provider, transport, config


def call(shim, retry=False):
    params = {"name": CALL["tool"], "arguments": CALL["arguments"], "request_id": CALL["request_id"]}
    if retry:
        params = {"name": "adp___operation_retry", "arguments": {"request_id": CALL["request_id"]}}
    result = shim.handle({"method": "tools/call", "params": params})
    return result, json.loads(result["content"][0]["text"])


@pytest.mark.parametrize("changed", ["sub", "org_id", "iss", "gateway", "deployment"])
@pytest.mark.parametrize("retry", [True, False])
def test_lost_response_cannot_replay_under_another_binding(shim_client, monkeypatch, changed, retry):
    shim, identity, provider, transport, config = shim_client
    first, receipt = call(shim)
    assert first["isError"] and receipt["status"] == "unknown"
    assert provider.calls == 1
    if changed == "gateway":
        config.write_text(json.dumps({"gateway_url": "https://other.example.invalid/api"}))
    elif changed == "deployment":
        monkeypatch.setenv("ADP_DEPLOYMENT_ID", "other-deployment")
    else:
        identity[changed] += "-other"
    result, receipt = call(shim, retry=retry)
    assert result["isError"] and receipt["status"] == "rejected"
    assert receipt["operation_ref"] == CALL["request_id"]
    assert provider.calls == 1
    assert len(transport.requests) == 1
    assert shim.load_operation(CALL["request_id"])["binding"] == transport.saved[0]["binding"]
    assert shim.load_operation(CALL["request_id"])["status"] == "unknown"


def test_same_owner_refresh_recovers_original_after_lost_response(shim_client):
    shim, identity, provider, transport, _ = shim_client
    assert call(shim)[1]["status"] == "unknown"
    identity["iat"] = 2
    result, receipt = call(shim, retry=True)
    assert not result["isError"] and receipt["status"] == "confirmed"
    assert provider.calls == 1
    assert len(transport.requests) == 2
    assert transport.requests[0].get_header("Authorization") != transport.requests[1].get_header("Authorization")
    assert transport.saved[0]["binding"] == transport.saved[1]["binding"]
    assert "signature" not in json.dumps(transport.saved)
    result, repeated = call(shim)
    assert not result["isError"] and repeated == receipt
    assert transport.requests[-1].get_method() == "GET"
    assert provider.calls == 1
