"""Readiness reflects prerequisites without admitting checks or granting access."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.task_service_policy import TaskServicePolicyError
from src.orchestration import supervisor_readiness as readiness
from src.orchestration.supervisor_contract import PERSONA

RUNTIME = {
    "FEATURE_ORCHESTRATION_ENGINE_ENABLED": "true",
    "ADP_TASK_API_ADMISSION_ENABLED": "true",
    "ADP_TASK_API_HUMAN_ENABLED": "true",
    "ADP_TASK_API_WORKER_ENABLED": "true",
    "ADP_TASK_API_RECOVERY_ENABLED": "true",
    "ADP_TASK_API_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/worker",
    "ADP_TASK_DISPATCH_PRODUCER_ROLES": "arn:aws:iam::123456789012:role/dispatcher",
    "ADP_TASK_RECOVERY_PRODUCER_ROLES": "arn:aws:iam::123456789012:role/recovery",
    "ADP_TASK_WORKER_IMAGE_DIGESTS": "sha256:" + "a" * 64,
    "AGENT_AUTHORITY_TABLE": "test-authority",
    "AGENT_RUN_CREDENTIAL_KEY": "test-signing-key",
    "TASK_ARTIFACT_BUCKET_NAME": "test-artifacts",
}


@pytest.mark.parametrize("flag", [name for name in RUNTIME if name.endswith("_ENABLED")])
def test_disabled_service_is_unavailable(flag):
    result = readiness.service_readiness({**RUNTIME, flag: "false"})
    assert result["status"] == "unavailable" and result["code"] == "service_disabled"
    assert "not enabled" in result["message"]


@pytest.mark.parametrize(
    "key,code",
    [
        ("ADP_TASK_API_QUEUE_URL", "dispatch_unconfigured"),
        ("ADP_TASK_DISPATCH_PRODUCER_ROLES", "dispatch_unconfigured"),
        ("ADP_TASK_RECOVERY_PRODUCER_ROLES", "dispatch_unconfigured"),
        ("ADP_TASK_WORKER_IMAGE_DIGESTS", "worker_unconfigured"),
        ("AGENT_AUTHORITY_TABLE", "authority_unconfigured"),
        ("AGENT_RUN_CREDENTIAL_KEY", "authority_unconfigured"),
        ("TASK_ARTIFACT_BUCKET_NAME", "storage_unconfigured"),
    ],
)
def test_missing_runtime_binding_cannot_claim_ready(key, code):
    result = readiness.service_readiness({**RUNTIME, key: ""})
    assert result["status"] == "unavailable" and result["code"] == code
    assert "setup is incomplete" in result["message"]


@pytest.mark.parametrize("digest", ["disabled", "latest", "sha256:" + "a" * 63, "sha256:" + "a" * 64 + ",disabled"])
def test_unusable_worker_allowlist_is_unavailable(digest):
    assert readiness.service_readiness({**RUNTIME, "ADP_TASK_WORKER_IMAGE_DIGESTS": digest})["code"] == "worker_unconfigured"


def test_readiness_matches_shared_queue_and_protected_worker_fallbacks():
    shared = {**RUNTIME, "ADP_TASK_API_QUEUE_URL": "", "ADP_RUN_TASK_QUEUE_URL": RUNTIME["ADP_TASK_API_QUEUE_URL"]}
    assert readiness.service_readiness(shared)["status"] == "ready"
    protected = {
        **shared,
        "AGENT_AUTHORITY_ENABLED": "true",
        "AGENT_WORKER_IMAGE_DIGESTS": "sha256:" + "b" * 64,
        "ADP_TASK_WORKER_IMAGE_DIGESTS": "disabled",
    }
    assert readiness.service_readiness(protected)["status"] == "ready"
    protected["AGENT_WORKER_IMAGE_DIGESTS"] = ""
    assert readiness.service_readiness(protected)["code"] == "worker_unconfigured"


@pytest.fixture
def prerequisites(monkeypatch):
    for name, value in RUNTIME.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AGENT_AUTHORITY_ENABLED", raising=False)
    member = AsyncMock()
    policy = AsyncMock(return_value=SimpleNamespace(refusal=None, policy=SimpleNamespace(expires_at=datetime.now(UTC) + timedelta(hours=1))))
    store = MagicMock()
    store.get.return_value = {"status": "active", "task_scopes": ["submit"], "allowed_personas": [PERSONA]}
    monkeypatch.setattr(readiness, "require_live_human_membership", member)
    monkeypatch.setattr(readiness, "load_in_force_policy", policy)
    monkeypatch.setattr(readiness, "TaskServicePolicyStore", lambda: store)
    return member, policy, store


async def assess():
    return await readiness.readiness("db", SimpleNamespace(id="flow", org_id="tenant"), SimpleNamespace(owner_id="owner"))


async def test_unavailable_service_does_not_read_or_create_owner_policy(prerequisites, monkeypatch):
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "false")
    assert (await assess())["status"] == "unavailable"
    member, policy, store = prerequisites
    member.assert_not_called()
    policy.assert_not_called()
    store.get.assert_not_called()
    store.put.assert_not_called()


async def test_ready_reads_exact_tenant_owner_without_granting_access(prerequisites):
    assert (await assess()) == {"status": "ready", "code": None, "message": None}
    member, policy, store = prerequisites
    member.assert_awaited_once_with("db", user_id="owner", tenant_id="tenant")
    policy.assert_awaited_once_with("db", org_id="tenant", flow_id="flow")
    store.get.assert_called_once_with(tenant_id="tenant", canonical_principal_id="human:owner")
    store.put.assert_not_called()


async def test_revoked_owner_is_blocked_without_admin_bypass(prerequisites):
    prerequisites[0].side_effect = BootstrapRefusedError("revoked")
    assert (await assess())["code"] == "owner_unavailable"
    prerequisites[2].get.assert_not_called()


@pytest.mark.parametrize(
    "policy",
    [
        SimpleNamespace(refusal=None, policy=None),
        SimpleNamespace(refusal="refused", policy=SimpleNamespace(expires_at=datetime.now(UTC) + timedelta(hours=1))),
    ],
)
async def test_missing_or_refused_flow_authority_is_blocked(prerequisites, policy):
    prerequisites[1].return_value = policy
    result = await assess()
    assert result["status"] == "blocked" and result["code"] == "flow_approval_required"
    prerequisites[2].get.assert_not_called()


async def test_expired_approval_is_blocked(prerequisites):
    prerequisites[1].return_value.policy.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert (await assess())["code"] == "flow_approval_expired"
    prerequisites[2].get.assert_not_called()


@pytest.mark.parametrize(
    "policy",
    [
        None,
        {"status": "disabled", "task_scopes": ["submit"], "allowed_personas": [PERSONA]},
        {"status": "active", "task_scopes": ["read"], "allowed_personas": [PERSONA]},
        {"status": "active", "task_scopes": ["submit", "admin"], "allowed_personas": [PERSONA]},
        {"status": "active", "task_scopes": ["submit"], "allowed_personas": ["agent-task-investigator"]},
        {"status": "active", "task_scopes": ["submit", {}], "allowed_personas": [PERSONA]},
        {"status": "active", "task_scopes": ["submit"], "allowed_personas": None},
    ],
)
async def test_absent_or_restricted_enrollment_is_not_silently_expanded(prerequisites, policy):
    prerequisites[2].get.return_value = policy
    result = await assess()
    assert result["status"] == "blocked" and result["code"] == "owner_access_required"
    prerequisites[2].put.assert_not_called()


async def test_unreadable_policy_is_unavailable_not_missing(prerequisites):
    prerequisites[2].get.side_effect = TaskServicePolicyError("unavailable")
    result = await assess()
    assert result["status"] == "unavailable" and result["code"] == "owner_access_unavailable"
    prerequisites[2].put.assert_not_called()
