import base64
import hashlib
import io
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from modules.tools.platform.scripts.smoke import verify

from tools_facade import server

ENDPOINT = "https://tools.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp"
TOKEN = "synthetic-user-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
SEARCH = {"name": "websearch___search", "description": "Search ☃", "inputSchema": {
    "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
}}
OTHER = {"name": "internal___tool", "inputSchema": {"type": "object"}}


class Authority:
    allowed = True

    async def list_tools(self, headers):
        return {**await self.authorize(None, None, headers), "tools": [SEARCH]}

    async def authorize(self, tool, arguments, headers):
        if headers.get("authorization") != HEADERS["Authorization"]:
            raise HTTPException(403, "invalid user")
        return {"schema_version": "1.0", "allowed": self.allowed, "receipt_id": "authorized-receipt",
                "principal": {"user_id": "user-one", "root_human_id": "user-one",
                              "tenant_id": "tenant-one", "team_id": "team-one"}}


@pytest.fixture
def live_wire(monkeypatch):
    monkeypatch.setenv("ADP_TOOLS_AGENTCORE_URL", ENDPOINT)
    monkeypatch.setenv("ADP_TOOLS_FACADE_ROLE_ARN", "arn:aws:iam::123456789012:role/example-facade")
    monkeypatch.setenv("ADP_TOOLS_ASSERTION_KEY_ARN", "arn:aws:kms:us-east-1:123456789012:key/example")
    original_client = server.boto3.client
    state = {"calls": [], "pages": [{"tools": [SEARCH, OTHER]}], "search_error": False}

    def client(service, **kwargs):
        if service == "kms":
            return SimpleNamespace(sign=lambda **arguments: {"Signature": b"synthetic-signature"})
        return original_client(service, **kwargs)

    class Transport:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, content, headers):
            assert url == ENDPOINT
            packet = json.loads(content)
            claims = json.loads(base64.urlsafe_b64decode(headers["x-adp-assertion"] + "=="))["claims"]
            assert claims["method"] == packet["method"]
            assert claims["principal"]["tenant_id"] == headers["x-adp-tenant"] == "tenant-one"
            assert claims["receipt_id"] == "authorized-receipt"
            arguments = packet["params"] if packet["method"] == "tools/list" else packet["params"]["arguments"]
            assert claims["arguments_sha256"] == hashlib.sha256(
                json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
            state["calls"].append(packet)
            if packet["method"] == "tools/list":
                assert claims["tool"] == "tools/list"
                index = 1 if arguments.get("cursor") else 0
                result = {**state["pages"][index], "_meta": {"adp_receipt_id": claims["receipt_id"]}}
                if state.get("bad_receipt"):
                    result["_meta"]["adp_receipt_id"] = "wrong-receipt"
            else:
                assert claims["tool"] == packet["params"]["name"] == "websearch___search"
                result = {"structuredContent": {"result": {
                    "status": "confirmed", "execution_id": arguments["execution_id"],
                    "request_id": arguments["request_id"], "receipt_id": claims["receipt_id"],
                }}}
                if state["search_error"]:
                    result = {"isError": True, "content": [{"type": "text", "text": "provider failed"}]}
                if state.get("change_after_search"):
                    state["pages"] = [{"tools": [SEARCH]}]
            envelope = {"jsonrpc": "2.0", "id": packet["id"], "result": result}
            if state.get("bad_id"):
                envelope["id"] = "wrong-id"
            if state.get("rpc_error"):
                envelope = {"jsonrpc": "2.0", "id": packet["id"], "error": {"code": -32000}}
            return httpx.Response(200, json=envelope, request=httpx.Request("POST", url))

    monkeypatch.setattr(server.boto3, "client", client)
    monkeypatch.setattr(server.httpx, "AsyncClient", Transport)
    return state


def test_live_discovery_hashes_raw_pages_without_exposing_unauthorized_tools(live_wire):
    live_wire["pages"] = [{"tools": [SEARCH], "nextCursor": "second"}, {"tools": [OTHER]}]
    client = TestClient(server.create_app(gateway=Authority()))
    response = client.get("/api/agent/tools?live=true", headers=HEADERS)
    assert response.status_code == 200
    result = response.json()
    assert result["tools"] == [server.client_tool_description(server.ToolDescription.model_validate(SEARCH))]
    assert result["discovery"] == {
        "gateway_url_sha256": hashlib.sha256(ENDPOINT.encode()).hexdigest(),
        "tools_list_sha256": hashlib.sha256(json.dumps(
            [SEARCH, OTHER], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
    }
    assert [call["params"] for call in live_wire["calls"]] == [{}, {"cursor": "second"}]


@pytest.mark.parametrize("headers,allowed", [({}, True), ({"Authorization": "Bearer foreign"}, True),
                                             (HEADERS, False)])
def test_live_discovery_requires_existing_user_authority(live_wire, headers, allowed):
    authority = Authority()
    authority.allowed = allowed
    response = TestClient(server.create_app(gateway=authority)).get("/api/agent/tools?live=true", headers=headers)
    assert response.status_code == 403
    assert live_wire["calls"] == []


@pytest.mark.parametrize("pages", [
    [{"tools": []}], [{"tools": [{"name": SEARCH["name"], "inputSchema": "broken"}]}],
    [{"tools": [SEARCH, SEARCH]}], [{"tools": [SEARCH], "nextCursor": "again"},
                                   {"tools": [OTHER], "nextCursor": "again"}],
])
def test_broken_schema_and_incomplete_discovery_fail_closed(live_wire, pages):
    live_wire["pages"] = pages
    response = TestClient(server.create_app(gateway=Authority())).get("/api/agent/tools?live=true", headers=HEADERS)
    assert response.status_code == 503
    assert "discovery" not in response.json()


@pytest.mark.parametrize("failure", ["bad_receipt", "bad_id", "rpc_error"])
def test_discovery_rejects_unbound_or_failed_mcp_responses(live_wire, failure):
    live_wire[failure] = True
    response = TestClient(server.create_app(gateway=Authority())).get("/api/agent/tools?live=true", headers=HEADERS)
    assert response.status_code == 503


class FacadeOpener:
    def __init__(self):
        self.client = TestClient(server.create_app(gateway=Authority()))

    def open(self, request, **kwargs):
        response = self.client.request(request.get_method(), request.full_url,
                                       headers=dict(request.header_items()), content=request.data)
        result = io.BytesIO(response.content)
        result.status = response.status_code
        return result


def test_smoke_exercises_signed_list_search_and_list_through_facade(live_wire):
    digest = verify(FacadeOpener(), "https://facade.example.invalid", TOKEN, ENDPOINT)
    assert digest == hashlib.sha256(json.dumps(
        [SEARCH, OTHER], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    assert [call["method"] for call in live_wire["calls"]] == ["tools/list", "tools/call", "tools/list"]


def test_smoke_cannot_pass_against_different_deployed_gateway(live_wire):
    with pytest.raises(ValueError, match="does not match"):
        verify(FacadeOpener(), "https://facade.example.invalid", TOKEN, ENDPOINT + "-different")
    assert [call["method"] for call in live_wire["calls"]] == ["tools/list"]


def test_search_cannot_run_on_a_facade_bound_to_another_gateway(live_wire):
    response = TestClient(server.create_app(gateway=Authority())).post("/api/agent/tools/call", headers={
        **HEADERS, "x-adp-expected-gateway-sha256": "f" * 64,
    }, json={"tool": SEARCH["name"], "arguments": {"query": "example.com"},
             "request_id": "00000000-0000-4000-8000-000000000099"})
    assert response.status_code == 409
    assert live_wire["calls"] == []


def test_search_provider_failure_fails_smoke(live_wire):
    live_wire["search_error"] = True
    with pytest.raises(ValueError, match="did not complete successfully"):
        verify(FacadeOpener(), "https://facade.example.invalid", TOKEN, ENDPOINT)


def test_changed_live_schema_cannot_be_published_under_initial_digest(live_wire):
    live_wire["change_after_search"] = True
    with pytest.raises(ValueError, match="digest changed"):
        verify(FacadeOpener(), "https://facade.example.invalid", TOKEN, ENDPOINT)
