from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.internal import tools_authorize as routes
from tests.internal.test_tools_authorize import BODY, HEADERS, HUMAN, decision_api  # noqa: F401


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
