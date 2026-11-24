"""An unavailable native model must never reach root/Activity/work creation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.agentauth import gitlab_model_readiness as readiness
from src.agentauth.model_policy import ModelPolicyError


@pytest.mark.asyncio
async def test_no_selected_model_refuses_before_destination_or_evidence_lookup(monkeypatch):
    monkeypatch.setattr(readiness.service, "build_explain", AsyncMock(return_value={"effective_model_id": None}))
    policy = AsyncMock()
    monkeypatch.setattr(readiness, "_resolve_active_allowlist_policy", policy)
    with pytest.raises(ModelPolicyError, match="class_default_unavailable"):
        await readiness.require_gitlab_model_ready(None, tenant_id="tenant", human_id="human", persona="agent-codex-developer")
    policy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("invocable,selectable", [(None, True), (False, False), (True, False), (True, True)])
@pytest.mark.parametrize("persona", ["agent-codex-developer", "agent-codex-reviewer", "agent-task-gpt-developer"])
async def test_current_selection_policy_applies_without_native_probe_prerequisite(monkeypatch, invocable, selectable, persona):
    monkeypatch.setattr(readiness.service, "build_explain", AsyncMock(return_value={"effective_model_id": "model", "effective_is_candidate": False}))
    monkeypatch.setattr(
        readiness,
        "_resolve_active_allowlist_policy",
        AsyncMock(
            return_value=SimpleNamespace(
                context="context",
                routing_user_id="human",
                service_restriction_pattern_sets=[],
                service_policy_unavailable_reason=None,
                tenant_patterns=["allowed"],
            )
        ),
    )
    monkeypatch.setattr(readiness, "resolve_effective_destination", AsyncMock(return_value=("111111111111", "us-east-1")))
    catalogue = AsyncMock(
        return_value=[SimpleNamespace(canonical_model_id="model", selectable=selectable, invocable=invocable, reason="probing_disabled")]
    )
    monkeypatch.setattr(readiness.catalogue_service, "build_model_catalogue", catalogue)
    require_evidence = persona == "agent-task-gpt-developer"
    if selectable and (not require_evidence or invocable is True):
        await readiness.require_gitlab_model_ready(None, tenant_id="tenant", human_id="human", persona=persona)
    else:
        with pytest.raises(ModelPolicyError):
            await readiness.require_gitlab_model_ready(None, tenant_id="tenant", human_id="human", persona=persona)
    assert catalogue.await_args.kwargs["require_evidence"] is require_evidence
    assert catalogue.await_args.kwargs["tenant_allowed_patterns"] == ["allowed"]
