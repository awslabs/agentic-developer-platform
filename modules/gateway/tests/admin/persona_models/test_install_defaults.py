"""Install configuration is resumable, preserves owners, and creates no SDK proof."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select

from src.admin.persona_models.bootstrap_defaults import initialize_default
from src.admin.persona_models.catalogue import persona_harness_contract_revision, recommended_model_id
from src.admin.persona_models.catalogue_service import compute_request_shape_sha256
from src.shared.models.audit import AuditLog
from src.shared.models.bedrock_routing import BedrockDestinationRegistry
from src.shared.models.persona_model_catalogue import ModelInvocabilityEvidence
from src.shared.models.persona_models import PersonaModelPolicySetting, PersonaModelPreference, PersonaPlatformDefault

PERSONA = "agent-codex-developer"
MODEL = "openai.gpt-6-luna"
ACCOUNT = "111111111111"
ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/operator/install-session"


async def initialize(session, **changes):
    args = dict(persona_key=PERSONA, canonical_model_id=None, installer_arn=ARN, expected_account=ACCOUNT, region="us-east-1", operation_id=uuid4())
    args.update(changes)
    return await initialize_default(session, **args)


@pytest.fixture(autouse=True)
async def prepared(session, monkeypatch):
    monkeypatch.setenv("BG_PLATFORM_BEDROCK_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setenv("BG_AWS_REGION", "us-east-1")
    monkeypatch.setenv("BG_MODEL_PROBE_ENABLED", "false")
    monkeypatch.setenv("BG_MODEL_PROBE_MAX_SLOTS_PER_CYCLE", "0")
    monkeypatch.setenv("BG_MODEL_PROBE_BUDGET_USD_PER_CYCLE", "0")
    monkeypatch.setenv("BG_MODEL_PROBE_MAX_BUDGET_USD_PER_ATTEMPT", "0")
    session.add(PersonaModelPolicySetting(compatibility_class="codex-sdk", revision=1, posture_revision=1, enforcement_posture="enforcing"))
    await session.commit()


async def test_fresh_default_without_probe_or_registered_user_and_idempotent_retry(session):
    response = await initialize(session)
    assert response["status"] == "initialized" and response["configured"]
    assert response["canonical_model_id"] == recommended_model_id(PERSONA) == "openai.gpt-6-sol"
    assert response["runtime_verified"] is False and response["sdk_evidence"] is None
    default = await session.get(PersonaPlatformDefault, PERSONA)
    assert default.harness_contract_revision == persona_harness_contract_revision(PERSONA)
    assert default.updated_by is None
    assert (await initialize(session, canonical_model_id=MODEL))["status"] == "preserved"
    assert default.canonical_model_id == "openai.gpt-6-sol"
    assert await session.scalar(select(ModelInvocabilityEvidence)) is None
    audits = list(await session.scalars(select(AuditLog)))
    assert len(audits) == 1
    assert audits[0].actor_id is None
    assert audits[0].details["installer_principal_arn"] == ARN
    assert audits[0].details["selection_source"] == "shipped_recommendation"


async def test_selected_override_and_personal_preference_preserved(session):
    preference = PersonaModelPreference(
        org_id="org",
        principal_kind="human",
        principal_source="self",
        principal_id="person",
        persona_key=PERSONA,
        canonical_model_id="openai.gpt-6-astra",
        revision=8,
        updated_by="person",
        updated_by_source="self",
    )
    session.add(preference)
    await session.commit()
    result = await initialize(session, canonical_model_id=MODEL)
    assert result["canonical_model_id"] == MODEL
    await session.refresh(preference)
    assert (preference.canonical_model_id, preference.revision) == ("openai.gpt-6-astra", 8)
    assert (await session.scalar(select(AuditLog))).details["selection_source"] == "installer_override"


@pytest.mark.parametrize("model", [None, "openai.gpt-6-astra"])
async def test_existing_persona_including_explicit_clear_is_never_rewritten(session, model):
    session.add(
        PersonaPlatformDefault(
            persona_key=PERSONA,
            compatibility_class="codex-sdk",
            canonical_model_id=model,
            harness_contract_revision="0.155.1",
            revision=4,
            updated_by="administrator",
        )
    )
    await session.commit()
    result = await initialize(session, canonical_model_id=MODEL)
    assert result["status"] == "preserved" and result["configured"] is bool(model)
    row = await session.get(PersonaPlatformDefault, PERSONA)
    assert (row.canonical_model_id, row.revision, row.updated_by) == (model, 4, "administrator")
    assert await session.scalar(select(AuditLog)) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"active_default_model_id": "openai.gpt-6-astra"},
        {"candidate_default_model_id": "openai.gpt-6-astra"},
        {"revision": 2},
        {"updated_by": "administrator"},
        {"harness_contract_revision": "0.155.1"},
    ],
)
async def test_class_default_candidate_or_edit_is_never_shadowed(session, changes):
    row = await session.get(PersonaModelPolicySetting, "codex-sdk")
    for key, value in changes.items():
        setattr(row, key, value)
    await session.commit()
    result = await initialize(session)
    assert result["status"] == "preserved" and result["reason"] == "existing_class_configuration"
    assert await session.get(PersonaPlatformDefault, PERSONA) is None
    await session.refresh(row)
    assert all(getattr(row, key) == value for key, value in changes.items())


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"canonical_model_id": "luna"}, "unknown_model"),
        ({"canonical_model_id": "global.anthropic.claude-sonnet-5"}, "harness_incompatible"),
        ({"persona_key": "unknown"}, "unknown_persona"),
        ({"expected_account": "222222222222"}, "installer_target_mismatch"),
        ({"region": "us-west-2"}, "installer_target_mismatch"),
        ({"installer_arn": "admin-user"}, "installer_identity_invalid"),
        ({"installer_arn": "arn:aws:sts::222222222222:assumed-role/operator/session"}, "installer_identity_invalid"),
    ],
)
async def test_invalid_source_or_target_never_creates_configuration(session, changes, reason):
    with pytest.raises(HTTPException) as exc:
        await initialize(session, **changes)
    assert exc.value.detail["reason"] == reason
    assert await session.get(PersonaPlatformDefault, PERSONA) is None


async def add_proof(session, **changes):
    now = datetime.now(UTC)
    session.add(
        BedrockDestinationRegistry(
            id="platform",
            account_id=ACCOUNT,
            region="us-east-1",
            role_arn=f"arn:aws:iam::{ACCOUNT}:role/probe",
            is_platform_registered=True,
            routing_capable=True,
            verified_at=now,
            label="Platform",
            registered_by_user_id="installer",
        )
    )
    data = dict(
        account_id=ACCOUNT,
        region="us-east-1",
        canonical_model_id=MODEL,
        compatibility_class="codex-sdk",
        harness_contract_revision=persona_harness_contract_revision(PERSONA),
        request_shape_sha256=compute_request_shape_sha256(MODEL, PERSONA),
        outcome="proven",
        provider_request_id="fixture-real-sdk-request",
        verified_at=now,
        expires_at=now + timedelta(hours=1),
        updated_at=now,
    )
    data.update(changes)
    session.add(ModelInvocabilityEvidence(**data))
    await session.commit()


async def test_existing_exact_native_proof_is_reported_truthfully_without_reprobe(session):
    await add_proof(session)
    result = await initialize(session, canonical_model_id=MODEL)
    assert result["evidence_status"] == "fresh_sdk_proof"
    assert result["sdk_evidence"]["provider_request_id"] == "fixture-real-sdk-request"
    assert result["runtime_verified"] is False
    assert len(list(await session.scalars(select(ModelInvocabilityEvidence)))) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"account_id": "222222222222"},
        {"region": "us-west-2"},
        {"canonical_model_id": "openai.gpt-6-sol"},
        {"compatibility_class": "claude-agent-sdk"},
        {"harness_contract_revision": "old-sdk"},
        {"request_shape_sha256": compute_request_shape_sha256(MODEL, "agent-codex-reviewer")},
        {"expires_at": datetime.now(UTC) - timedelta(hours=1)},
        {"provider_request_id": ""},
        {"outcome": "refused"},
    ],
)
async def test_unusable_proof_does_not_become_claimed_success_or_block_initial_config(session, changes):
    await add_proof(session, **changes)
    result = await initialize(session, canonical_model_id=MODEL)
    assert result["status"] == "initialized"
    assert result["sdk_evidence"] is None and result["evidence_status"] != "fresh_sdk_proof"
    assert result["runtime_verified"] is False


async def test_preview_is_read_only(session):
    result = await initialize(session, check=True)
    assert result["status"] == "would_initialize"
    assert await session.get(PersonaPlatformDefault, PERSONA) is None
    assert await session.scalar(select(AuditLog)) is None


async def test_audit_failure_cannot_commit_selection(session):
    def fail_audit(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO security_audit_logs"):
            raise RuntimeError("audit unavailable")

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", fail_audit)
    try:
        with pytest.raises(RuntimeError, match="audit unavailable"):
            await initialize(session)
    finally:
        event.remove(engine, "before_cursor_execute", fail_audit)
    assert await session.get(PersonaPlatformDefault, PERSONA) is None
