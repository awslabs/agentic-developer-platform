"""Automatic hooks authenticate one immutable repository and cannot use legacy fallback."""

import hashlib
import json
import sys
import time
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import automation
import pytest
from gitlab import handler

INSTANCE = "https://gitlab.example.test"
TOKEN = f"adp1.{hashlib.sha256(INSTANCE.encode()).hexdigest()}.7." + "a" * 43


@pytest.fixture
def registration(monkeypatch):
    row = {
        "id": f"{hashlib.sha256(INSTANCE.encode()).hexdigest()}:7",
        "active": True,
        "lease_until": int(time.time()) + 180,
        "webhook_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
        "binding": json.dumps({"instance": INSTANCE, "project_id": 7}),
    }
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_INSTANCE", INSTANCE)
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_TABLE", "fixture-table")
    monkeypatch.setenv("ADP_GITLAB_PROJECT_REGISTRY_ENABLED", "false")
    monkeypatch.setenv("ADP_GITLAB_MODEL_POLICY_ENABLED", "false")
    monkeypatch.setattr(automation, "project", lambda project_id: row if project_id == 7 else None)
    monkeypatch.setattr(handler, "_webhook_secret", "fixture-legacy-token")
    monkeypatch.setattr(handler, "_webhook_secret_expires_at", 0)
    return row


def test_project_token_is_bound_to_instance_project_and_fresh_lease(registration):
    assert automation.authenticate({"x-gitlab-token": TOKEN}) == {
        "instance": INSTANCE,
        "project_id": 7,
    }
    assert automation.authenticate({"x-gitlab-token": TOKEN.replace(".7.", ".8.")}) is None
    assert automation.authenticate({"x-gitlab-token": TOKEN[:-1] + "b"}) is None
    registration["lease_until"] = int(time.time()) - 1
    assert automation.authenticate({"x-gitlab-token": TOKEN}) is None


def test_dynamic_hook_cannot_impersonate_another_project(registration):
    response = handler.handler(
        {"headers": {"x-gitlab-token": TOKEN}, "body": json.dumps({"project": {"id": 8}})}, None
    )
    assert response["statusCode"] == 403


def test_managed_project_never_accepts_legacy_token_even_when_disabled(registration):
    registration["active"] = False
    body = json.dumps({"project": {"id": 7}})
    response = handler.handler(
        {"headers": {"x-gitlab-token": "fixture-legacy-token"}, "body": body}, None
    )
    assert response["statusCode"] == 403
    response = handler.handler({"headers": {"x-gitlab-token": TOKEN}, "body": body}, None)
    assert response["statusCode"] == 401


def test_valid_automatic_issue_mention_uses_protected_dispatch(registration, monkeypatch):
    from datetime import UTC, datetime

    publisher = Mock()
    publisher.publish_envelope.return_value = "fixture-message"
    monkeypatch.setattr(handler, "_get_sqs_publisher", lambda: publisher)
    payload = {
        "object_kind": "note",
        "project": {"id": 7, "path_with_namespace": "product/api"},
        "issue": {"iid": 3},
        "user": {"id": 42, "username": "member", "name": "Member"},
        "object_attributes": {
            "id": 81,
            "note": "@agent-codex-developer implement this",
            "noteable_type": "Issue",
            "created_at": datetime.now(UTC).isoformat(),
        },
    }
    response = handler.handler(
        {"headers": {"x-gitlab-token": TOKEN}, "body": json.dumps(payload)}, None
    )
    assert response["statusCode"] == 200 and json.loads(response["body"])["status"] == "accepted"
    call = publisher.publish_envelope.call_args
    assert call.kwargs["model_root"] == {
        "source": "gitlab",
        "subject": "42",
        "instance": INSTANCE,
        "project_id": 7,
    }
    assert call.args[0]["persona"] == "agent-codex-developer"
