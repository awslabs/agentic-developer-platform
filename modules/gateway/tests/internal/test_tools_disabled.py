"""A retained disabled target must neither stop discovery nor gain authority."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.auth import caller_provenance
from src.internal import tools_disabled, tools_knowledge

ROLE = "arn:aws:iam::123456789012:role/fixture-gateway"
HEADERS = {
    "x-caller-identity": "arn:aws:sts::123456789012:assumed-role/fixture-gateway/session",
    "x-adp-edge-provenance": "fixture-edge",
    "x-adp-knowledge-edge-provenance": "fixture-private",
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ADP_TOOLS_GATEWAY_ROLE_ARN", ROLE)
    monkeypatch.setenv("ADP_TOOLS_KNOWLEDGE_EDGE_PROVENANCE", "fixture-private")
    monkeypatch.setattr(caller_provenance, "get_settings", lambda: SimpleNamespace(trust_apigw_headers=True, apigw_provenance_secret="fixture-edge"))

    def forbidden(*args, **kwargs):
        pytest.fail("disabled metadata must not call Door, publish provenance, or obtain runtime authority")

    monkeypatch.setattr(tools_knowledge, "forward_door", forbidden)
    monkeypatch.setattr(tools_knowledge, "publish_catalogue", forbidden)
    monkeypatch.setattr(tools_knowledge, "current_binding", forbidden)
    app = FastAPI()
    app.include_router(tools_disabled.router)
    with TestClient(app) as result:
        yield result


def test_disabled_target_keeps_metadata_traversable_without_any_tools(client):
    for method, params, expected in [
        ("initialize", {"protocolVersion": "2025-03-26"}, "protocolVersion"),
        ("ping", {}, None),
        ("tools/list", {}, "tools"),
    ]:
        response = client.post(tools_disabled.PATH, headers=HEADERS, json={"jsonrpc": "2.0", "id": "original-id", "method": method, "params": params})
        assert response.status_code == 200
        assert response.json()["id"] == "original-id"
        if expected == "tools":
            assert response.json()["result"] == {"tools": []}
        elif expected:
            assert response.json()["result"][expected] == params[expected]


@pytest.mark.parametrize(
    "method,params",
    [
        ("tools/call", {"name": "search_jira", "arguments": {"adp_assertion": "claimed-proof"}}),
        ("tools/list", {"cursor": "unowned-page"}),
        ("resources/read", {"uri": "private"}),
        ("unknown", {}),
    ],
)
def test_disabled_target_rejects_every_data_operation(client, method, params):
    response = client.post(tools_disabled.PATH, headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert response.status_code == 403


@pytest.mark.parametrize("key", list(HEADERS))
def test_disabled_metadata_requires_both_edge_proofs_and_the_exact_gateway_role(client, key):
    for value in (None, "foreign"):
        headers = dict(HEADERS)
        if value is None:
            headers.pop(key)
        else:
            headers[key] = value
        response = client.post(tools_disabled.PATH, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == 403


@pytest.mark.parametrize(
    "packet",
    [
        [],
        {"jsonrpc": "2.0", "id": True, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}, "authority": "claimed"},
    ],
)
def test_malformed_metadata_is_refused(client, packet):
    assert client.post(tools_disabled.PATH, headers=HEADERS, json=packet).status_code == 400


def test_metadata_request_has_a_small_body_bound(client):
    assert client.post(tools_disabled.PATH, headers=HEADERS, content=b"x" * 16385).status_code == 413
