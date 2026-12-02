"""Bad site selectors produce a recoverable input error, never a login prompt."""

from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tools_facade.atlassian_input import site_input_error
from tools_facade.server import AgentCoreClient, Decision, GatewayAuthorizer, create_app

SITE = "00000000-0000-4000-8000-000000000010"
RUN = "00000000-0000-4000-8000-000000000020"
LAPTOP = {"Authorization": "Bearer offline-owner"}
DEVBOX = {"x-adp-crew-host-assertion": "offline-host", "x-agent-runid": RUN}


class Authority(GatewayAuthorizer):
    def __init__(self, *, allowed=True):
        self.reply = {
            "schema_version": "1.0", "allowed": allowed, "receipt_id": "owner-receipt",
            "principal": {"user_id": "owner", "root_human_id": "owner", "tenant_id": "tenant", "team_id": "team"},
            "run_id": RUN, "workload_id": "host", "host_generation": 1, "run_expires_at": 4102444800,
            "atlassian_connection": {"id": "owned-connection", "revision": "revision-one", "site_id": SITE},
        }
        self.arguments = []
        self.outcomes = []

    async def authorize_call(self, call, headers, **kwargs):
        self.arguments.append(deepcopy(call.arguments))
        return self.reply

    async def recover(self, *args, **kwargs):
        return self.reply

    async def close(self, *args, **kwargs):
        return self.reply

    async def record_outcome(self, payload):
        self.outcomes.append(payload)
        return {"status": "recorded"}


class Provider(AgentCoreClient):
    def __init__(self):
        self.calls = []

    async def _request(self, method, tool, arguments, decision):
        self.calls.append((method, tool, deepcopy(arguments)))
        return {"jsonrpc": "2.0", "id": "provider", "result": {"structuredContent": {"key": "EXAMPLE-1"}}}


@pytest.mark.parametrize("headers", [LAPTOP, DEVBOX])
@pytest.mark.parametrize("tool", ["atlassian___search_jira", "atlassian___get_jira_issue"])
@pytest.mark.parametrize("selector", [
    "https://team.atlassian.net", "team.atlassian.net", "team", "auto", None,
    "00000000-0000-4000-8000-000000000099",
])
def test_wrong_site_is_explained_without_provider_dispatch_and_corrected_read_succeeds(headers, tool, selector):
    authority, provider = Authority(), Provider()
    client = TestClient(create_app(gateway=authority, agentcore=provider))
    arguments = {"jql": "project = EXAMPLE"} if tool.endswith("search_jira") else {"issueIdOrKey": "EXAMPLE-1"}
    if selector is not None:
        arguments["cloudId"] = selector
    call = {"tool": tool, "request_id": str(uuid4()), "arguments": arguments}
    refused = client.post("/agent/tools/call", json=call, headers=headers)
    assert refused.status_code == 200, refused.text
    receipt = refused.json()
    assert receipt["status"] == "confirmed" and receipt["result_status"] == "error"
    error = receipt["result"]["result"]
    assert error["isError"] is True
    assert error["structuredContent"] == {
        "error": "invalid_site_identifier", "parameter": "cloudId", "expected_site_id": SITE, "provider_called": False,
    }
    assert SITE in error["content"][0]["text"] and "signing in again is unnecessary" in error["content"][0]["text"]
    assert authority.arguments == [arguments] and provider.calls == []
    assert authority.outcomes[-1]["result_status"] == "failed"
    # Replaying the original request returns the stored input error without a provider call.
    replay = client.post("/agent/tools/call", json=call, headers=headers)
    assert replay.status_code == 200 and replay.json() == receipt
    assert provider.calls == []
    corrected = {**call, "request_id": str(uuid4()), "arguments": {**arguments, "cloudId": SITE}}
    success = client.post("/agent/tools/call", json=corrected, headers=headers)
    assert success.status_code == 200, success.text
    assert success.json()["result_status"] == "success"
    assert provider.calls == [("tools/call", tool, corrected["arguments"])]
    assert authority.arguments[-1] == corrected["arguments"]
    for result in (receipt, success.json()):
        close = client.post(f'/agent/tools/executions/{result["execution_id"]}/close?tool={tool}', headers=headers)
        assert close.status_code == 200, close.text
        assert close.json()["cleanup_status"] == "confirmed"


def test_unapproved_caller_does_not_receive_a_selected_site_hint():
    provider = Provider()
    client = TestClient(create_app(gateway=Authority(allowed=False), agentcore=provider))
    response = client.post("/agent/tools/call", headers=LAPTOP, json={
        "tool": "atlassian___get_jira_issue", "request_id": str(uuid4()), "arguments": {"cloudId": "team"},
    })
    assert response.status_code == 403 and SITE not in response.text
    assert provider.calls == []


def test_local_read_diagnostic_preserves_other_operations_and_native_admission():
    decision = Decision.model_validate(Authority().reply)
    for tool in ("atlassian___create_jira_issue", "atlassian___get_project_context", "websearch___search"):
        assert site_input_error(tool, {"cloudId": "team"}, decision) is None
    native = decision.model_copy(update={"native_admission": object()})
    assert site_input_error("atlassian___search_jira", {"cloudId": "team"}, native) is None
    unbound = decision.model_copy(update={"atlassian_connection": None})
    assert site_input_error("atlassian___search_jira", {"cloudId": "team"}, unbound) is None
