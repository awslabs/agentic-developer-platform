"""Exercise the stored write through the façade and the real core contract."""

import hashlib
import json

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from tools_facade import server
from tools_facade.executions import ATLASSIAN_WRITES, ExecutionStore


@pytest.fixture
def jira_handoff_store(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("ADP_TOOLS_EXECUTION_TABLE", "jira-write-handoff-test")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="jira-write-handoff-test", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "execution_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "execution_id", "AttributeType": "S"}])
        yield


@pytest.mark.parametrize("tool", sorted(ATLASSIAN_WRITES))
def test_stored_jira_write_reaches_core_without_local_recovery_fields(monkeypatch, jira_handoff_store, tool):
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "offline-jira-contract-test-secret")
    from src.internal.tool_adapter_authority import require_recorded_write

    release = {"contract_version": "1.0", "source_revision": "a" * 40,
               "image_digest": "sha256:" + "b" * 64, "group": "tool-connectors",
               "group_generation": 1, "backend_generation": 1}
    monkeypatch.setenv("ADP_TOOL_ADAPTER_RELEASE", json.dumps(release))
    monkeypatch.setenv("ADP_TOOLS_ATLASSIAN_WRITES_ENABLED", "true")
    monkeypatch.setenv("ADP_TOOLS_ATLASSIAN_WRITES_SHA256", "c" * 64)
    request_id = "00000000-0000-4000-8000-000000000099"
    connection = {"id": "connection", "revision": "revision", "site_id": "site"}
    arguments = {"cloudId": "site"}
    if tool == "atlassian___create_jira_issue":
        arguments.update(projectKey="APP", summary="Example", issueType="Task")
        locator = None
    else:
        arguments["issueIdOrKey"] = "APP-1"
        locator = dict(arguments)
    approval = {"tool": tool, "request_id": request_id,
                "payload_sha256": hashlib.sha256(server.canonical(arguments)).hexdigest(),
                "policy_revision": 1, "consent_source": "explicit"}

    class Gateway:
        async def authorize(self, actual_tool, actual_arguments, headers):
            assert actual_tool == tool and actual_arguments == arguments
            assert headers["authorization"] == "Bearer fixture-owner"
            return {"schema_version": "1.0", "allowed": True, "receipt_id": "receipt",
                    "principal": {"user_id": "owner", "root_human_id": "owner",
                                  "tenant_id": "tenant", "team_id": "team"},
                    "connection_id": connection["id"], "atlassian_connection": connection,
                    "connection_scopes": ["write:jira:agent-interface"], "atlassian_approval": approval}

    dispatches = []

    class Provider:
        async def invoke(self, actual_tool, actual_arguments, decision):
            operation = decision._atlassian_operation
            # This is the actual receiving validator, not a copied field list.
            require_recorded_write({"atlassian_operation": operation,
                "atlassian_approval": decision.atlassian_approval,
                "principal": decision.principal.model_dump(), "tool": actual_tool,
                "receipt_id": decision.receipt_id, "connection": decision.atlassian_connection,
                "arguments_sha256": hashlib.sha256(server.canonical(actual_arguments)).hexdigest()}, release)
            dispatches.append(operation)
            return {"result": {"structuredContent": {"key": "APP-1"}}}

    response = TestClient(server.create_app(gateway=Gateway(), agentcore=Provider())).post(
        "/agent/tools/call", headers={"Authorization": "Bearer fixture-owner"},
        json={"tool": tool, "arguments": arguments, "request_id": request_id})
    assert response.status_code == 200
    assert response.json()["status"] == "confirmed"
    assert response.json()["result_status"] == "success"
    assert len(dispatches) == 1
    store = ExecutionStore()
    operation = store._client().get_item(TableName=store._table(),
        Key={"execution_id": {"S": dispatches[0]["operation_id"]}}, ConsistentRead=True)["Item"]
    stored = json.loads(operation["atlassian_binding"]["S"])
    assert stored["readback_locator"] == locator
    assert stored["approval"] == dispatches[0]["approval"] == approval
    assert stored["connection"] == dispatches[0]["connection"] == connection
    assert stored["release"] == dispatches[0]["release"] == release
