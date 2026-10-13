"""Recover a signed search outcome across the façade and Lambda provider boundary."""

import base64
import hashlib

import boto3
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from moto import mock_aws

from agentcore_tools.gateway_search import GatewaySearch
from tools_facade.server import AgentCoreClient, create_app

CALL = {"tool": "websearch___search", "arguments": {"query": "example"},
        "request_id": "00000000-0000-4000-8000-000000000099"}
HEADERS = {"Authorization": "Bearer original"}


class Authority:
    def __init__(self):
        self.denied = False

    async def authorize(self, tool, arguments, headers):
        return await self.recover(tool, headers)

    async def recover(self, tool, headers):
        if self.denied or headers.get("authorization") not in {"Bearer original", "Bearer refreshed"}:
            raise HTTPException(403, "tool authority refused")
        return {"schema_version": "1.0", "allowed": True, "receipt_id": "receipt-one",
                "principal": {"user_id": "user-one", "root_human_id": "user-one",
                              "tenant_id": "tenant-one", "team_id": "team-one"}}


@pytest.fixture
def search_table(monkeypatch):
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(TableName="gateway-search", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"},
                       {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"},
                                  {"AttributeName": "arrived_at", "AttributeType": "S"}])
        client.create_table(TableName="facade-executions", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "execution_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "execution_id", "AttributeType": "S"},
                                  {"AttributeName": "cleanup_partition", "AttributeType": "S"},
                                  {"AttributeName": "next_cleanup_at", "AttributeType": "N"}],
            GlobalSecondaryIndexes=[{"IndexName": "cleanup-due",
                "KeySchema": [{"AttributeName": "cleanup_partition", "KeyType": "HASH"},
                              {"AttributeName": "next_cleanup_at", "KeyType": "RANGE"}],
                "Projection": {"ProjectionType": "ALL"}}])
        monkeypatch.setenv("ADP_TOOLS_TABLE", "gateway-search")
        monkeypatch.setenv("ADP_TOOLS_EXECUTION_TABLE", "facade-executions")
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        yield client


def test_gateway_search_lost_reply_recovers_confirmed_result_without_requery(search_table):
    class SearchProvider(AgentCoreClient):
        def __init__(self):
            self.calls = []
            self.store = GatewaySearch(search_table)

        async def invoke(self, tool, arguments, decision):
            claims = {"principal": decision.principal.model_dump(exclude={"root_human_id"}),
                      "receipt_id": decision.receipt_id}
            if tool == "websearch___search":
                def paid_search(query, *, before_search):
                    before_search()
                    self.calls.append(query)
                    return {"status": "completed", "results": [{"url": "https://example.com", "text": "sample"}]}
                receipt = self.store.search(arguments, claims, paid_search, lambda: (claims, arguments))
                assert receipt["status"] == "confirmed"
                raise RuntimeError("reply lost after provider confirmation")
            assert tool == "websearch___operation_get"
            receipt = self.store.operation_get(arguments, claims)
            return {"jsonrpc": "2.0", "result": {"result": receipt}}

    authority, provider = Authority(), SearchProvider()
    first = TestClient(create_app(gateway=authority, agentcore=provider)).post(
        "/agent/tools/call", json=CALL, headers=HEADERS)
    assert first.status_code == 202 and first.json()["status"] == "unknown"
    restarted = TestClient(create_app(gateway=authority, agentcore=provider))
    path = f'/agent/tools/executions/{first.json()["execution_id"]}/operations/{CALL["request_id"]}'
    recovered = restarted.get(path, params={"tool": CALL["tool"]},
                              headers={"Authorization": "Bearer refreshed"})
    assert recovered.status_code == 200 and recovered.json()["status"] == "confirmed"
    assert recovered.json()["receipt_id"] == first.json()["receipt_id"]
    result = recovered.json()["result"]["result"]["result"]["result"]
    assert result["results"][0]["url"] == "https://example.com"
    artifact = restarted.get(path + "/artifacts/result", params={"tool": CALL["tool"]}, headers=HEADERS)
    assert artifact.status_code == 200
    assert hashlib.sha256(base64.b64decode(artifact.json()["data_base64"])).hexdigest() == artifact.json()["sha256"]
    repeated = restarted.post("/agent/tools/call", json=CALL, headers=HEADERS)
    assert repeated.status_code == 200 and repeated.json() == recovered.json()
    assert provider.calls == [{"query": "example"}]
    authority.denied = True
    assert restarted.get(path, params={"tool": CALL["tool"]}, headers=HEADERS).status_code == 403


def test_gateway_search_malformed_response_cannot_confirm_operation(search_table):
    class MalformedProvider(AgentCoreClient):
        async def invoke(self, tool, arguments, decision):
            return {"jsonrpc": "2.0", "result": {"isError": True}}

    response = TestClient(create_app(gateway=Authority(), agentcore=MalformedProvider())).post(
        "/agent/tools/call", json=CALL, headers=HEADERS)
    assert response.status_code == 202 and response.json()["status"] == "unknown"
