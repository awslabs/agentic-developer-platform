"""Dynamic metadata refresh never grants policy and never disables static tools."""

from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from tools_facade.server import create_app

CORE = {"name": "websearch___search", "description": "Search", "inputSchema": {"type": "object"}}
KNOWLEDGE = {"name": "knowledge___search", "description": "Knowledge", "inputSchema": {"type": "object"}}
HEADERS = {"Authorization": "Bearer fixture-human-token"}


@pytest.mark.parametrize("headers", [
    {"x-adp-native-test-capability": "untrusted"},
    {"x-adp-native-test-operation": "untrusted"},
    {"x-adp-native-test-capability": "untrusted", "x-adp-native-test-operation": "untrusted"},
])
def test_asserted_native_headers_do_not_bypass_the_native_authorizer(headers):
    authority = Authority()
    client = TestClient(create_app(gateway=authority, agentcore=SimpleNamespace()))
    response = client.post("/agent/tools/call", headers={**HEADERS, **headers}, json={
        "tool": "knowledge___search", "arguments": {"query": "private"},
        "request_id": "00000000-0000-4000-8000-000000000001",
    })
    assert response.status_code == 403
    assert authority.calls == []


class Authority:
    def __init__(self):
        self.ready = False
        self.changed = False
        self.calls = []

    def decision(self):
        user = "other" if self.changed else "fixture-human"
        return {
            "schema_version": "1.0",
            "allowed": True,
            "receipt_id": "fixture-receipt",
            "principal": {
                "user_id": user,
                "root_human_id": user,
                "tenant_id": "fixture-tenant",
                "team_id": "fixture-team",
            },
        }

    async def list_tools(self, headers):
        self.calls.append("list")
        return {
            **self.decision(),
            "tools": [CORE, *([KNOWLEDGE] if self.ready else [])],
            "dynamic_catalogue_unavailable": not self.ready,
        }

    async def authorize(self, tool, arguments, headers):
        self.calls.append("authorize")
        assert self.ready
        return self.decision()


@pytest.mark.parametrize("failure", [False, True])
def test_refresh_reads_authority_again_and_preserves_core_on_discovery_failure(failure):
    authority = Authority()
    calls = []

    async def discover(decision, *, require_search):
        calls.append(require_search)
        if failure:
            raise httpx.ConnectError("fixture unavailable")
        authority.ready = True
        return {}

    client = TestClient(create_app(gateway=authority, agentcore=SimpleNamespace(discover=discover)))
    response = client.get("/agent/tools", headers=HEADERS)
    assert response.status_code == 200
    names = [tool["name"] for tool in response.json()["tools"]]
    assert names == [CORE["name"], *([] if failure else [KNOWLEDGE["name"]])]
    assert response.json()["dynamic_catalogue_status"] == ("unavailable" if failure else "ready")
    assert calls == [False] and authority.calls == ["list"] * (1 if failure else 2)


def test_identity_cannot_change_during_metadata_refresh():
    authority = Authority()

    async def discover(decision, **kwargs):
        authority.ready = authority.changed = True

    response = TestClient(create_app(gateway=authority, agentcore=SimpleNamespace(discover=discover))).get(
        "/agent/tools", headers=HEADERS
    )
    assert response.status_code == 403


def test_direct_knowledge_call_refreshes_before_call_authorization():
    authority = Authority()
    events = []

    async def discover(decision, **kwargs):
        events.append("discover")
        authority.ready = True

    async def invoke(tool, arguments, decision):
        events.append("invoke")
        return {
            "jsonrpc": "2.0",
            "result": {
                "content": [{"type": "text", "text": "own-sentinel"}],
                "_meta": {"adp_receipt_id": decision.receipt_id},
            },
        }

    client = TestClient(create_app(gateway=authority, agentcore=SimpleNamespace(discover=discover, invoke=invoke)))
    response = client.post(
        "/agent/tools/call",
        headers=HEADERS,
        json={
            "tool": "knowledge___search",
            "arguments": {"query": "sentinel"},
            "request_id": "00000000-0000-4000-8000-000000000001",
        },
    )
    assert response.status_code == 200 and "own-sentinel" in response.text
    assert authority.calls == ["list", "list", "authorize"] and events == ["discover", "invoke"]
