from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.internal import tools_authorize as routes
from tests.internal.test_tools_authorize import BODY, HEADERS, HUMAN, bearer_identity, decision_api  # noqa: F401
from tests.internal.test_tools_authorize_host import HOST_HEADERS, host_identity


@pytest.fixture
def audit_api(decision_api, monkeypatch):  # noqa: F811
    client, runtime, read, policy, budget, db = decision_api
    denied = Mock()
    monkeypatch.setattr(
        routes,
        "ActivityService",
        lambda **kwargs: SimpleNamespace(record_tool_denial=denied, record_tool_call=client.app.state.tool_activity_recorder),
    )
    return client, runtime, policy, denied


def test_authenticated_denial_is_recorded_without_input_or_error_payload(audit_api):
    client, _, policy, denied = audit_api
    policy["consented_tools"] = []
    response = client.post("/internal/v1/tools/authorize", json={**BODY, "arguments": {"secret": "private"}}, headers=HEADERS)
    assert response.status_code == 403
    denied.assert_called_once_with(
        tenant_id="tenant-one",
        user_id=HUMAN,
        team_id="team-one",
        run_id="run-one",
        tool="websearch___search",
        request_id=None,
        denial_code="personal_preference",
        origin="adp_agent",
    )


def test_unverified_identity_is_not_attributed_to_a_user(audit_api, monkeypatch):
    client, _, _, denied = audit_api
    monkeypatch.setattr(routes, "verified_caller_identity", lambda *args, **kwargs: "arn:aws:iam::123456789012:role/forged")
    assert client.post("/internal/v1/tools/authorize", json=BODY, headers=HEADERS).status_code == 403
    denied.assert_not_called()


def test_audit_failure_does_not_change_the_original_denial(audit_api):
    client, _, policy, denied = audit_api
    policy["consented_tools"] = []
    denied.side_effect = RuntimeError("sensitive storage error")
    response = client.post("/internal/v1/tools/authorize", json=BODY, headers=HEADERS)
    assert response.status_code == 403 and response.json() == {"detail": "tool_not_consented"}


def test_listing_and_allowed_call_do_not_create_denial_rows(audit_api):
    client, _, policy, denied = audit_api
    assert client.post("/internal/v1/tools/authorize", json=BODY, headers=HEADERS).status_code == 200
    policy["status"] = "disabled"
    assert client.post("/internal/v1/tools/authorize", json={"schema_version": "1.0", "action": "list"}, headers=HEADERS).status_code == 403
    denied.assert_not_called()


@pytest.mark.parametrize("caller,origin", [("client", "user_client"), ("host", "dev_box"), ("worker", "adp_agent"), ("chat", "adp_agent")])
@pytest.mark.parametrize("allowed", [True, False])
def test_call_origin_comes_from_verified_identity_for_allowed_and_denied_calls(audit_api, monkeypatch, caller, origin, allowed):
    client, _, policy, denied = audit_api
    headers = HEADERS
    if caller == "client":
        bearer_identity(monkeypatch)
        headers = {"x-adp-user-authorization": "Bearer signed-login"}
    elif caller == "host":
        monkeypatch.setattr(routes, "authenticate_crew_host", AsyncMock(return_value=host_identity()))
        headers = HOST_HEADERS
    elif caller == "chat":
        context = (
            SimpleNamespace(tenant_id="tenant-one", user_id=HUMAN, sandbox_uid="sandbox-one", expires_at=4102444800),
            SimpleNamespace(run_id="chat-run"),
        )
        monkeypatch.setattr(routes, "authenticate_crew", AsyncMock(return_value=context))
        headers = {"x-adp-chat-capability": "verified-chat-capability"}
    if not allowed:
        policy["consented_tools"] = []
    # A client-controlled label never overrides the authenticated caller type.
    claimed_origin = "user_client" if origin == "dev_box" else "dev_box"
    response = client.post("/internal/v1/tools/authorize", json=BODY, headers={**headers, "x-adp-tool-origin": claimed_origin})
    assert response.status_code == (200 if allowed else 403), response.text
    recorder = client.app.state.tool_activity_recorder if allowed else denied
    recorder.assert_called_once()
    assert recorder.call_args.kwargs["origin"] == origin
    assert recorder.call_args.kwargs["user_id"] == HUMAN


def test_origin_cannot_be_supplied_in_the_tool_authorization_body(audit_api):
    client, _, _, denied = audit_api
    response = client.post("/internal/v1/tools/authorize", json={**BODY, "origin": "dev_box"}, headers=HEADERS)
    assert response.status_code == 422
    client.app.state.tool_activity_recorder.assert_not_called()
    denied.assert_not_called()
