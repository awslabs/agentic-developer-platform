"""The dedicated destination qualifies only the selected supervisor contract."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.admin.persona_models.probe_destination import bootstrap_probe_credentials
from src.internal.persona_model_probe_service import ProbeConflictError, claim_probe, complete_probe, start_probe
from src.shared.models.bedrock_routing import BedrockDestinationRegistry
from src.shared.models.persona_model_catalogue import ModelInvocabilityEvidence, ModelProbeCycle
from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault
from src.tasks.personas import TASK_PERSONAS
from tests.internal.test_platform_probe_setup import prepare, sqlite_routing_lock  # noqa: F401

PERSONA = "agent-task-flow-supervisor"
MODEL = "global.anthropic.claude-opus-5-5"


async def setup(db, monkeypatch):
    _, result = await prepare(db, monkeypatch)
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", json.dumps([MODEL]))
    db.add(PersonaPlatformDefault(persona_key=PERSONA, compatibility_class="anthropic_messages", canonical_model_id=MODEL))
    await db.commit()
    return await db.get(BedrockDestinationRegistry, result["destination_id"])


@pytest.mark.parametrize("qualified", [False, True])
@pytest.mark.parametrize("outcome", ["proven", "error"])
async def test_dedicated_supervisor_keeps_budget_and_records_only_exact_task_proof(db_session, monkeypatch, qualified, outcome):
    destination = await setup(db_session, monkeypatch)
    if qualified:
        destination.routing_capable, destination.verified_at = True, datetime.now(UTC)
        await db_session.commit()
    # Other Task profiles and the ordinary SDK sweep cannot use this identity.
    assert not (await claim_probe(db_session, task_persona="agent-task-investigator")).claimed
    assert not (await claim_probe(db_session)).claimed
    issued = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", issued)
    claim = await claim_probe(db_session, task_persona=PERSONA)
    assert claim.claimed and claim.slot.canonical_model_id == MODEL
    profile = TASK_PERSONAS[PERSONA]
    assert claim.slot.compatibility_class == "anthropic_messages"
    assert claim.slot.harness_contract_revision == profile.harness_contract_revision
    assert claim.slot.expected_request_shape_sha256 == profile.request_shape_sha256
    await start_probe(db_session, slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=profile.request_shape_sha256)
    assert issued.await_count == 1 and claim.slot.status == "started"
    if outcome == "proven":
        with pytest.raises(ProbeConflictError, match="provider request ID"):
            await complete_probe(
                db_session,
                slot_id=claim.slot.id,
                lease_token=claim.lease_token,
                outcome=outcome,
                request_shape_sha256=profile.request_shape_sha256,
                provider_request_id=None,
                error_code=None,
            )
    await complete_probe(
        db_session,
        slot_id=claim.slot.id,
        lease_token=claim.lease_token,
        outcome=outcome,
        request_shape_sha256=profile.request_shape_sha256,
        provider_request_id="real-provider-receipt",
        error_code=None,
    )
    evidence = (await db_session.scalars(select(ModelInvocabilityEvidence))).one()
    assert evidence.compatibility_class == "anthropic_messages"
    assert evidence.harness_contract_revision == profile.harness_contract_revision
    assert evidence.request_shape_sha256 == profile.request_shape_sha256
    assert evidence.outcome == outcome
    assert destination.is_usable_for_routing is (qualified or outcome == "proven")
    generic = await db_session.scalar(select(ModelInvocabilityEvidence).where(ModelInvocabilityEvidence.compatibility_class == "claude-agent-sdk"))
    assert generic is None
    cycle = (await db_session.scalars(select(ModelProbeCycle))).one()
    assert float(cycle.reserved_usd) == float(cycle.started_usd) == 0.30
    assert not (await claim_probe(db_session, task_persona=PERSONA)).claimed


@pytest.mark.parametrize("change", ["revision", "shape", "class", "selection", "allowlist", "disabled", "customer_destination"])
async def test_supervisor_start_revalidates_before_issuing_credentials(db_session, monkeypatch, change):
    destination = await setup(db_session, monkeypatch)
    claim = await claim_probe(db_session, task_persona=PERSONA)
    if change == "revision":
        claim.slot.harness_contract_revision = "task-messages-v1"
    elif change == "shape":
        claim.slot.expected_request_shape_sha256 = "0" * 64
    elif change == "class":
        claim.slot.compatibility_class = "claude-agent-sdk"
    elif change == "selection":
        await db_session.delete(await db_session.get(PersonaPlatformDefault, PERSONA))
    elif change == "allowlist":
        monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", '["openai.gpt-6-luna"]')
    elif change == "disabled":
        monkeypatch.setenv("BG_MODEL_PROBE_ENABLED", "false")
    else:
        destination.is_platform_registered = False
        destination.owner_org_id, destination.credential_id = "tenant", "connection"
    await db_session.commit()
    issued = AsyncMock()
    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", issued)
    with pytest.raises(ProbeConflictError):
        await start_probe(
            db_session, slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=claim.slot.expected_request_shape_sha256
        )
    issued.assert_not_awaited()
    assert claim.slot.status == "reserved"


@pytest.mark.parametrize("change", ["retained", "removed", "changed"])
async def test_supervisor_start_rechecks_saved_human_preference(db_session, monkeypatch, change):
    from src.internal.persona_model_probe_service import _probe_profiles

    await setup(db_session, monkeypatch)
    await db_session.delete(await db_session.get(PersonaPlatformDefault, PERSONA))
    preference = PersonaModelPreference(
        org_id="owner-org",
        principal_kind="human",
        principal_source="self",
        principal_id="owner",
        persona_key=PERSONA,
        canonical_model_id=MODEL,
        updated_by="owner",
        updated_by_source="self",
    )
    db_session.add(preference)
    await db_session.commit()
    claim = await claim_probe(db_session, task_persona=PERSONA)
    assert claim.claimed and claim.slot.canonical_model_id == MODEL
    if change == "removed":
        await db_session.delete(preference)
    elif change == "changed":
        preference.canonical_model_id = next(p.canonical_model_id for p in _probe_profiles(PERSONA) if p.canonical_model_id != MODEL)
    await db_session.commit()
    issued = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", issued)
    args = dict(slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=claim.slot.expected_request_shape_sha256)
    if change == "retained":
        await start_probe(db_session, **args)
        issued.assert_awaited_once()
        assert claim.slot.status == "started"
    else:
        with pytest.raises(ProbeConflictError, match="not an admitted platform destination"):
            await start_probe(db_session, **args)
        issued.assert_not_awaited()
        assert claim.slot.status == "reserved"
        cycle = (await db_session.scalars(select(ModelProbeCycle))).one()
        assert cycle.started_usd == 0


async def test_supervisor_credentials_allow_only_selected_model_invoke(db_session, monkeypatch):
    destination = await setup(db_session, monkeypatch)
    claim = await claim_probe(db_session, task_persona=PERSONA)
    calls = []

    def assume(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            access_key_id="key",
            secret_access_key="secret",
            session_token="token",
            region="us-east-1",
            expiration=(datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
        )

    monkeypatch.setattr("src.admin.persona_models.probe_destination.assume_role", assume)
    await bootstrap_probe_credentials(destination, claim.slot)
    statement = json.loads(calls[0]["session_policy"])["Statement"][0]
    assert statement == {
        "Effect": "Allow",
        "Action": ["bedrock:InvokeModel"],
        "Resource": [
            "arn:aws:bedrock:us-east-1:111111111111:inference-profile/" + MODEL,
            "arn:aws:bedrock:*::foundation-model/anthropic.claude-opus-5-5",
        ],
    }
    assert calls[0]["external_id"] == "adp-platform:" + destination.id
