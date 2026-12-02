"""A one-model Claude SDK probe uses the existing slot and dedicated destination."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from src.admin.persona_models.catalogue import HARNESS_CONTRACT_REVISION
from src.admin.persona_models.probe_destination import bootstrap_probe_credentials
from src.admin.persona_models.request_shape_manifest import expected_request_shape
from src.internal.persona_model_probe_routes import ClaimRequest
from src.internal.persona_model_probe_service import ProbeConflictError, claim_probe, complete_probe, start_probe
from src.shared.models.bedrock_routing import BedrockDestinationRegistry
from src.shared.models.persona_model_catalogue import ModelInvocabilityEvidence, ModelProbeCycle
from tests.internal.test_platform_probe_setup import prepare, sqlite_routing_lock  # noqa: F401

MODEL = "global.anthropic.claude-sonnet-5"


@pytest.mark.parametrize(
    "extra",
    [
        {"native_persona": "agent-codex-developer"},
        {"native_model": "openai.gpt-6-luna"},
        {"task_persona": "agent-task-investigator"},
        {"task_input_transport": "chunked-v1"},
        {"destination_id": "other"},
        {"max_budget_usd": "1"},
        {"harness_contract_revision": "old"},
    ],
)
def test_claude_claim_accepts_no_other_profile_or_authority(extra):
    with pytest.raises(ValidationError):
        ClaimRequest(claude_model=MODEL, **extra)


@pytest.mark.parametrize("model", ["sonnet5", "openai.gpt-6-luna", "global.anthropic.claude-unknown", "*"])
def test_claude_claim_requires_current_canonical_manifest_model(model):
    with pytest.raises(ValidationError):
        ClaimRequest(claude_model=model)


@pytest.mark.asyncio
@pytest.mark.parametrize("qualified", [False, True])
@pytest.mark.parametrize("outcome", ["proven", "error"])
async def test_explicit_claude_slot_retains_budget_and_only_records_real_completion(db_session, monkeypatch, qualified, outcome):
    _, result = await prepare(db_session, monkeypatch)
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", json.dumps([MODEL]))
    destination = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    if qualified:
        destination.routing_capable, destination.verified_at = True, datetime.now(UTC)
        await db_session.commit()
    # The ordinary scheduled cycle must still exclude this dedicated identity.
    assert not (await claim_probe(db_session)).claimed
    issued = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", issued)
    claim = await claim_probe(db_session, claude_model=MODEL)
    assert claim.claimed and claim.slot.canonical_model_id == MODEL
    assert claim.slot.expected_request_shape_sha256 == expected_request_shape(MODEL)
    assert claim.slot.harness_contract_revision == HARNESS_CONTRACT_REVISION
    await start_probe(db_session, slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=claim.slot.expected_request_shape_sha256)
    assert claim.slot.status == "started" and claim.slot.paid_attempt_started_at
    assert issued.await_count == 1
    if outcome == "proven":
        with pytest.raises(ProbeConflictError, match="provider request ID"):
            await complete_probe(
                db_session,
                slot_id=claim.slot.id,
                lease_token=claim.lease_token,
                outcome=outcome,
                request_shape_sha256=claim.slot.expected_request_shape_sha256,
                provider_request_id=None,
                error_code=None,
            )
    receipt = await complete_probe(
        db_session,
        slot_id=claim.slot.id,
        lease_token=claim.lease_token,
        outcome=outcome,
        request_shape_sha256=claim.slot.expected_request_shape_sha256,
        provider_request_id="provider-1",
        error_code=None,
    )
    assert receipt.evidence_recorded
    assert destination.is_usable_for_routing is (qualified or outcome == "proven")
    evidence = (await db_session.scalars(select(ModelInvocabilityEvidence))).one()
    assert evidence.canonical_model_id == MODEL and evidence.outcome == outcome
    cycle = (await db_session.scalars(select(ModelProbeCycle))).one()
    assert str(cycle.started_usd) == str(cycle.reserved_usd) and float(cycle.started_usd) == 0.30
    assert not (await claim_probe(db_session, claude_model=MODEL)).claimed
    assert not (await claim_probe(db_session, native_persona="agent-codex-developer")).claimed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("harness_contract_revision", "old"),
        ("expected_request_shape_sha256", "0" * 64),
        ("compatibility_class", "codex-sdk"),
        ("canonical_model_id", "sonnet5"),
    ],
)
async def test_start_rechecks_claude_contract_before_credentials(db_session, monkeypatch, field, value):
    await prepare(db_session, monkeypatch)
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", "[]")
    claim = await claim_probe(db_session, claude_model=MODEL)
    setattr(claim.slot, field, value)
    await db_session.commit()
    issued = AsyncMock()
    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", issued)
    with pytest.raises(ProbeConflictError):
        await start_probe(
            db_session, slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=claim.slot.expected_request_shape_sha256
        )
    issued.assert_not_awaited()
    assert claim.slot.status == "reserved"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [MODEL, "us.anthropic.claude-sonnet-4-6"])
async def test_claude_session_limits_model_profile_and_streaming_actions(db_session, monkeypatch, model):
    _, result = await prepare(db_session, monkeypatch)
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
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
    slot = SimpleNamespace(
        canonical_model_id=model,
        region="us-east-1",
        account_id="111111111111",
        id="slot",
        compatibility_class="claude-agent-sdk",
        harness_contract_revision=HARNESS_CONTRACT_REVISION,
        expected_request_shape_sha256=expected_request_shape(model),
    )
    await bootstrap_probe_credentials(row, slot)
    statement = json.loads(calls[0]["session_policy"])["Statement"][0]
    assert statement["Action"] == ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    assert statement["Resource"][0] == f"arn:aws:bedrock:us-east-1:111111111111:inference-profile/{model}"
    foundation = model.split(".", 1)[1]
    regions = ["*"] if model.startswith("global.") else ["us-east-1", "us-east-2", "us-west-2"]
    assert statement["Resource"][1:] == [f"arn:aws:bedrock:{region}::foundation-model/{foundation}" for region in regions]
    assert calls[0]["role_arn"] == row.role_arn
    assert calls[0]["external_id"] == "adp-platform:" + row.id


@pytest.mark.asyncio
async def test_explicit_claude_cannot_admit_a_tenant_connection_or_escape_allowlist(db_session, monkeypatch):
    _, result = await prepare(db_session, monkeypatch)
    assert not (await claim_probe(db_session, claude_model=MODEL)).claimed  # Existing Codex-only allowlist.
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", json.dumps([MODEL]))
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    row.owner_org_id, row.credential_id = "tenant", "retained-connection"
    row.is_platform_registered = False
    row.routing_capable, row.verified_at = True, datetime.now(UTC)
    await db_session.commit()
    assert not (await claim_probe(db_session, claude_model=MODEL)).claimed
