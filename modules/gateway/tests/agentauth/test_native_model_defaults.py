"""Native install defaults need current policy, not a configured probe scheduler."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.admin.persona_models.bootstrap_defaults import initialize_default
from src.admin.persona_models.catalogue import persona_harness_contract_revision
from src.agentauth.gitlab_model_readiness import require_gitlab_model_ready
from src.agentauth.model_policy import ModelPolicyError, resolve_decision, validate_live_decision
from src.agentauth.runtime_posture import LivePosture
from src.proxy.bedrock_routing import BedrockTarget, bedrock_routing_resolver
from src.shared.models.organization import User
from src.shared.models.persona_model_catalogue import ModelInvocabilityEvidence
from src.shared.models.persona_models import PersonaModelPolicySetting, PersonaPlatformDefault, ServicePrincipal
from tests.agentauth.test_model_policy import active_allowlist_revision, live_snapshot

MODEL = "openai.gpt-6-sol"
ACCOUNT = "111111111111"


@pytest.fixture(autouse=True)
async def prepared(db_session, monkeypatch):
    monkeypatch.setenv("BG_PLATFORM_BEDROCK_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setenv("BG_AWS_REGION", "us-east-1")
    monkeypatch.setenv("BG_MODEL_PROBE_ENABLED", "false")
    monkeypatch.setenv("BG_MODEL_PROBE_MAX_SLOTS_PER_CYCLE", "0")
    db_session.add_all(
        [
            PersonaModelPolicySetting(compatibility_class="codex-sdk", revision=1, posture_revision=1, enforcement_posture="enforcing"),
            User(id="user-a", org_id="tenant-a", team_id="team-a", email="native@example.test", cognito_sub="native-sub"),
        ]
    )
    await db_session.commit()
    monkeypatch.setattr(
        bedrock_routing_resolver, "resolve", AsyncMock(return_value=BedrockTarget(account_id=ACCOUNT, region="us-east-1", rung="user"))
    )


def selection(persona, **changes):
    compatibility = "codex-sdk"
    model = changes.pop("model", MODEL)
    revision = persona_harness_contract_revision(persona)
    values = dict(
        mappings={persona: model},
        persona_contracts={persona: {"compatibility_class": compatibility, "harness_contract_revision": revision}},
        class_defaults={compatibility: {"model_id": None, "posture": "enforcing", "posture_revision": 1}},
        allowlist_policy_revision=active_allowlist_revision(),
    )
    values.update(changes)
    frozen = live_snapshot(**values)
    decision = resolve_decision(frozen, invocation_id="native-run", persona=persona)
    live = LivePosture(
        compatibility_class=compatibility,
        posture="enforcing",
        posture_revision=1,
        observed_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(seconds=30),
        source="live",
    )
    return frozen, decision, live


async def validate(db, persona, *, require_evidence=None, **changes):
    frozen, decision, live = selection(persona, **changes)
    return await validate_live_decision(db, snapshot=frozen, decision=decision, live=live, require_evidence=require_evidence)


@pytest.mark.parametrize("persona", ["agent-codex-developer", "agent-codex-reviewer"])
async def test_fresh_native_install_default_is_runnable_without_probe_configuration(db_session, persona):
    await initialize_default(
        db_session,
        persona_key=persona,
        canonical_model_id=None,
        installer_arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/operator/session",
        expected_account=ACCOUNT,
        region="us-east-1",
        operation_id=uuid4(),
    )
    row = await db_session.get(PersonaPlatformDefault, persona)
    defaults = {
        persona: {
            "model_id": row.canonical_model_id,
            "compatibility_class": row.compatibility_class,
            "harness_contract_revision": row.harness_contract_revision,
            "revision": row.revision,
        }
    }
    decision = await validate(db_session, persona, mappings={}, persona_defaults=defaults)
    assert decision.resolution_source == "system-default"
    assert decision.resolved_model_id == row.canonical_model_id
    assert decision.destination_account_id == ACCOUNT
    assert decision.evidence_verified_at is None
    assert await db_session.scalar(select(ModelInvocabilityEvidence)) is None
    await require_gitlab_model_ready(db_session, tenant_id="tenant-a", human_id="user-a", persona=persona)
    assert await db_session.scalar(select(ModelInvocabilityEvidence)) is None


@pytest.mark.parametrize("persona", ["agent-codex-developer", "agent-codex-reviewer"])
async def test_live_allowlist_denial_remains_effective(db_session, monkeypatch, persona):
    monkeypatch.setenv("BG_MODEL_ALLOWED_MODELS_CONFIG", json.dumps({"tenant-a": []}))
    with pytest.raises(ModelPolicyError, match="not_permitted"):
        await validate(db_session, persona)


async def test_gitlab_live_allowlist_still_blocks_configured_default(db_session, monkeypatch):
    persona = "agent-codex-developer"
    await initialize_default(
        db_session,
        persona_key=persona,
        canonical_model_id=None,
        installer_arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/operator/session",
        expected_account=ACCOUNT,
        region="us-east-1",
        operation_id=uuid4(),
    )
    monkeypatch.setenv("BG_MODEL_ALLOWED_MODELS_CONFIG", json.dumps({"tenant-a": []}))
    with pytest.raises(ModelPolicyError, match="not_permitted"):
        await require_gitlab_model_ready(db_session, tenant_id="tenant-a", human_id="user-a", persona=persona)


@pytest.mark.parametrize("principal_kind,principal_id", [("human", "missing"), ("human", "foreign-user"), ("service_account", "missing-service")])
async def test_missing_or_foreign_principal_still_refused(db_session, principal_kind, principal_id):
    db_session.add(User(id="foreign-user", org_id="other-tenant", team_id="other", email="other@example.test"))
    await db_session.commit()
    with pytest.raises(ModelPolicyError, match="principal_unavailable"):
        await validate(db_session, "agent-codex-developer", principal_kind=principal_kind, principal_id=principal_id)


async def test_suspended_service_principal_still_refused(db_session):
    db_session.add(
        ServicePrincipal(
            canonical_service_principal_id="service-a", org_id="tenant-a", display_name="Service", status="suspended", approved_by="admin"
        )
    )
    await db_session.commit()
    with pytest.raises(ModelPolicyError, match="not_permitted"):
        await validate(db_session, "agent-codex-developer", principal_kind="service_account", principal_id="service-a")


async def test_unresolved_destination_does_not_become_permission(db_session, monkeypatch):
    monkeypatch.setattr(bedrock_routing_resolver, "resolve", AsyncMock(return_value=BedrockTarget(account_id=None, rung="user")))
    with pytest.raises(ModelPolicyError, match="destination_unavailable"):
        await validate(db_session, "agent-codex-developer")


@pytest.mark.parametrize(
    "model,reason", [("global.anthropic.claude-sonnet-5", "harness_incompatible"), ("openai.retired-model", "model_unavailable")]
)
async def test_catalogue_and_sdk_compatibility_still_apply(db_session, model, reason):
    with pytest.raises(ModelPolicyError, match=reason):
        await validate(db_session, "agent-codex-developer", model=model)


@pytest.mark.parametrize("persona", ["agent-codex-developer", "agent-codex-reviewer"])
async def test_explicit_certification_remains_evidence_gated(db_session, persona):
    with pytest.raises(ModelPolicyError, match="probing_disabled"):
        await validate(db_session, persona, require_evidence=True)


async def test_task_selection_contract_still_requires_its_exact_probe(db_session):
    from src.admin.persona_models.catalogue_service import validate_selection

    result = await validate_selection(
        db_session,
        org_id="tenant-a",
        principal_kind="human",
        canonical_principal_id="user-a",
        persona_key="agent-task-gpt-developer",
        model=MODEL,
        account_id=ACCOUNT,
        region="us-east-1",
    )
    assert result.reason == "probing_disabled"


async def test_stale_native_probe_is_not_relabelled_or_required(db_session):
    from src.admin.persona_models.catalogue_service import compute_request_shape_sha256

    now = datetime.now(UTC)
    db_session.add(
        ModelInvocabilityEvidence(
            account_id=ACCOUNT,
            region="us-east-1",
            canonical_model_id=MODEL,
            compatibility_class="codex-sdk",
            harness_contract_revision=persona_harness_contract_revision("agent-codex-developer"),
            request_shape_sha256=compute_request_shape_sha256(MODEL, "agent-codex-developer"),
            outcome="proven",
            provider_request_id="old-sdk-request",
            verified_at=now - timedelta(days=2),
            expires_at=now - timedelta(days=1),
            updated_at=now,
        )
    )
    await db_session.commit()
    decision = await validate(db_session, "agent-codex-developer")
    assert decision.evidence_verified_at is None
    assert (await db_session.scalar(select(ModelInvocabilityEvidence))).is_stale
