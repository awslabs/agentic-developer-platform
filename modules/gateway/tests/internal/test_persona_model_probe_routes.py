"""Gateway admission tests for the faithful PMM-03 harness probe."""

from __future__ import annotations

import importlib.util
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Table, event, select
from sqlalchemy.sql import visitors

from src.admin.persona_models.catalogue import PLATFORM_MODEL_CATALOGUE
from src.internal.persona_model_probe_routes import router, verify_model_probe_irsa
from src.internal.persona_model_probe_service import ProbeConflictError, claim_probe, complete_probe, start_probe
from src.proxy.bedrock_signing import DestinationCredentials
from src.shared.database import get_db
from src.shared.models.bedrock_routing import BedrockDestinationRegistry
from src.shared.models.persona_model_catalogue import ModelInvocabilityEvidence, ModelProbeCycle, ModelProbeSlot


def _enable(monkeypatch, *, slots: int = 2, cycle_budget: str = "0.02", attempt_budget: str = "0.01") -> None:
    monkeypatch.setenv("BG_PLATFORM_BEDROCK_ACCOUNT_ID", "111111111111")
    monkeypatch.setenv("BG_MODEL_PROBE_ENABLED", "true")
    monkeypatch.setenv("BG_MODEL_PROBE_MAX_SLOTS_PER_CYCLE", str(slots))
    monkeypatch.setenv("BG_MODEL_PROBE_BUDGET_USD_PER_CYCLE", cycle_budget)
    monkeypatch.setenv("BG_MODEL_PROBE_MAX_BUDGET_USD_PER_ATTEMPT", attempt_budget)


def _destination() -> BedrockDestinationRegistry:
    now = datetime.now(UTC)
    return BedrockDestinationRegistry(
        id="probe-destination",
        account_id="111111111111",
        role_arn="arn:aws:iam::111111111111:role/probe",
        credential_id=None,
        owner_org_id=None,
        is_platform_registered=True,
        routing_capable=True,
        verified_at=now,
        region="us-east-1",
        label="probe",
        registered_by_user_id="operator",
        created_at=now,
        updated_at=now,
    )


def test_gateway_manifest_is_the_sdk_generated_artifact():
    gateway_manifest = Path(__file__).parents[2] / "src/admin/persona_models/request-shape-manifest.json"
    sdk_manifest = Path(__file__).parents[3] / "agent-factory/agent/src/invocability-probe/request-shape-manifest.json"
    parsed = json.loads(gateway_manifest.read_text())
    assert parsed == json.loads(sdk_manifest.read_text())
    assert set(parsed["models"]) == {
        model.canonical_model_id for model in PLATFORM_MODEL_CATALOGUE if model.compatibility_class == "claude-agent-sdk"
    }


@pytest.mark.parametrize("outcome,hours_remaining,claimed", [("proven", 32, False), ("proven", 29, True), ("error", 29, False), ("error", -1, True)])
async def test_supervisor_evidence_renews_before_expiry_without_bypassing_failure_cooldown(
    db_session, monkeypatch, outcome, hours_remaining, claimed
):
    from src.internal.persona_model_probe_service import _probe_profiles
    from src.shared.models.persona_models import PersonaPlatformDefault

    _enable(monkeypatch)
    model = _probe_profiles("agent-task-flow-supervisor")[0]
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", json.dumps([model.canonical_model_id]))
    monkeypatch.setenv("BG_MODEL_PROBE_EVIDENCE_TTL_HOURS", "48")
    now = datetime.now(UTC)
    evidence = ModelInvocabilityEvidence(
        account_id="111111111111",
        region="us-east-1",
        canonical_model_id=model.canonical_model_id,
        compatibility_class=model.compatibility_class,
        harness_contract_revision=model.harness_contract_revision,
        request_shape_sha256=model.digest,
        outcome=outcome,
        provider_request_id="old-receipt",
        verified_at=now - timedelta(hours=24),
        expires_at=now + timedelta(hours=hours_remaining),
        updated_at=now,
    )
    db_session.add_all(
        [
            _destination(),
            evidence,
            PersonaPlatformDefault(
                persona_key="agent-task-flow-supervisor",
                compatibility_class="anthropic_messages",
                canonical_model_id=model.canonical_model_id,
            ),
        ]
    )
    await db_session.commit()
    expiry = evidence.expires_at
    result = await claim_probe(db_session, task_persona="agent-task-flow-supervisor")
    assert result.claimed is claimed
    # Scheduling does not extend proof; only a real completed probe can do so.
    await db_session.refresh(evidence)
    assert evidence.expires_at.replace(tzinfo=UTC) == expiry.replace(tzinfo=UTC)
    if claimed:
        assert result.slot.harness_contract_revision == model.harness_contract_revision
        assert not (await claim_probe(db_session, task_persona="agent-task-flow-supervisor")).claimed


@pytest.mark.asyncio
async def test_default_configuration_is_inert(db_session):
    result = await claim_probe(db_session)
    assert result == result.__class__(claimed=False, reason="disabled")
    assert await db_session.scalar(select(ModelProbeCycle.id)) is None


async def test_supervisor_only_probes_configured_models_and_keeps_operator_allowlist(db_session, monkeypatch):
    from src.internal.persona_model_probe_service import _probe_profiles
    from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault

    _enable(monkeypatch)
    persona = "agent-task-flow-supervisor"
    db_session.add_all(
        [
            _destination(),
            PersonaPlatformDefault(
                persona_key=persona,
                compatibility_class="anthropic_messages",
                canonical_model_id=_probe_profiles(persona)[0].canonical_model_id,
            ),
        ]
    )
    await db_session.commit()
    first = await claim_probe(db_session, task_persona=persona)
    assert first.claimed
    # The ordinary default consumes one slot, not fourteen compatible models.
    assert not (await claim_probe(db_session, task_persona=persona)).claimed
    other = next(p.canonical_model_id for p in _probe_profiles(persona) if p.canonical_model_id != first.slot.canonical_model_id)
    db_session.add(
        PersonaModelPreference(
            org_id="another-product-org",
            principal_kind="human",
            principal_source="self",
            principal_id="owner",
            persona_key=persona,
            canonical_model_id=other,
            updated_by="owner",
            updated_by_source="self",
        )
    )
    await db_session.commit()
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", json.dumps([first.slot.canonical_model_id]))
    assert not (await claim_probe(db_session, task_persona=persona)).claimed
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", json.dumps([other]))
    # A saved human model preference is sufficient; the internal probe plane
    # must not inspect workflow activity to select or spend a bounded slot.
    second = await claim_probe(db_session, task_persona=persona)
    assert second.claimed and second.slot.canonical_model_id == other


@pytest.mark.parametrize("excluded", ["other_persona", "nonhuman"])
async def test_supervisor_ignores_other_persona_and_nonhuman_preferences(db_session, monkeypatch, excluded):
    from src.internal.persona_model_probe_service import _probe_profiles, supervisor_model_ids
    from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault

    _enable(monkeypatch)
    persona = "agent-task-flow-supervisor"
    default, other = [p.canonical_model_id for p in _probe_profiles(persona)[:2]]
    db_session.add_all(
        [
            _destination(),
            PersonaPlatformDefault(persona_key=persona, compatibility_class="anthropic_messages", canonical_model_id=default),
            PersonaModelPreference(
                org_id="org",
                principal_kind="service_account" if excluded == "nonhuman" else "human",
                principal_source="self",
                principal_id="owner",
                persona_key="agent-task-investigator" if excluded == "other_persona" else persona,
                canonical_model_id=other,
                updated_by="owner",
                updated_by_source="self",
            ),
        ]
    )
    await db_session.commit()
    assert await supervisor_model_ids(db_session) == {default}
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", json.dumps([other]))
    assert not (await claim_probe(db_session, task_persona=persona)).claimed
    assert await db_session.scalar(select(ModelProbeSlot.id)) is None


async def test_supervisor_inventory_reads_only_model_control_tables(db_session):
    from src.internal.persona_model_probe_service import _probe_profiles, supervisor_model_ids
    from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault

    persona = "agent-task-flow-supervisor"
    default, other = [p.canonical_model_id for p in _probe_profiles(persona)[:2]]
    db_session.add(PersonaPlatformDefault(persona_key=persona, compatibility_class="anthropic_messages", canonical_model_id=default))
    for org in ("first-org", "second-org"):
        db_session.add(
            PersonaModelPreference(
                org_id=org,
                principal_kind="human",
                principal_source="self",
                principal_id="owner",
                persona_key=persona,
                canonical_model_id=other,
                updated_by="owner",
                updated_by_source="self",
            )
        )
    await db_session.commit()
    db_session.expire_all()
    allowed = {"persona_platform_defaults", "persona_model_preferences"}
    observed = set()

    def check_tables(connection, statement, multiparams, params, execution_options):
        tables = {item.name for item in visitors.iterate(statement) if isinstance(item, Table)}
        assert tables <= allowed, f"Probe selection read outside the model control plane: {tables - allowed}"
        observed.update(tables)

    engine = db_session.get_bind()
    event.listen(engine, "before_execute", check_tables)
    try:
        assert await supervisor_model_ids(db_session) == {default, other}
    finally:
        event.remove(engine, "before_execute", check_tables)
    assert observed == allowed


async def test_supervisor_prioritizes_platform_default_and_region_with_one_slot(db_session, monkeypatch):
    from src.internal.persona_model_probe_service import _probe_profiles
    from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault

    _enable(monkeypatch, slots=1)
    monkeypatch.setenv("BG_AWS_REGION", "us-west-2")
    persona = "agent-task-flow-supervisor"
    other, default = [p.canonical_model_id for p in _probe_profiles(persona)[:2]]
    west = _destination()
    west.id, west.region = "west-destination", "us-west-2"
    db_session.add_all(
        [
            _destination(),
            west,
            PersonaPlatformDefault(persona_key=persona, compatibility_class="anthropic_messages", canonical_model_id=default),
            PersonaModelPreference(
                org_id="org",
                principal_kind="human",
                principal_source="self",
                principal_id="owner",
                persona_key=persona,
                canonical_model_id=other,
                updated_by="owner",
                updated_by_source="self",
            ),
        ]
    )
    await db_session.commit()
    result = await claim_probe(db_session, task_persona=persona)
    assert result.claimed
    assert (result.slot.canonical_model_id, result.slot.region) == (default, "us-west-2")


@pytest.mark.parametrize("preference_model", ["registered", "retired"])
async def test_installer_snapshot_requires_only_default_despite_unused_preference_and_extra_region(db_session, monkeypatch, preference_model):
    from src.internal.persona_model_probe_service import _probe_profiles
    from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault

    _enable(monkeypatch)
    persona = "agent-task-flow-supervisor"
    model = _probe_profiles(persona)[0]
    now = datetime.now(UTC)
    west = _destination()
    west.id, west.region = "unused-region", "us-west-2"
    db_session.add_all(
        [
            _destination(),
            west,
            PersonaPlatformDefault(persona_key=persona, compatibility_class="anthropic_messages", canonical_model_id=model.canonical_model_id),
            PersonaModelPreference(
                org_id="unused-org",
                principal_kind="human",
                principal_source="self",
                principal_id="former-owner",
                persona_key=persona,
                canonical_model_id=_probe_profiles(persona)[1].canonical_model_id if preference_model == "registered" else "retired-model",
                updated_by="former-owner",
                updated_by_source="self",
            ),
            ModelInvocabilityEvidence(
                account_id="111111111111",
                region="us-east-1",
                canonical_model_id=model.canonical_model_id,
                compatibility_class=model.compatibility_class,
                harness_contract_revision=model.harness_contract_revision,
                request_shape_sha256=model.digest,
                outcome="proven",
                provider_request_id="receipt",
                verified_at=now - timedelta(hours=1),
                expires_at=now + timedelta(hours=47),
                updated_at=now,
            ),
        ]
    )
    await db_session.commit()
    script = Path(__file__).parents[4] / "platform/scripts/task_model_snapshot.py"
    spec = importlib.util.spec_from_file_location("task_model_snapshot_test", script)
    payload = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(payload)
    execute = db_session.execute
    transaction_controls = []

    async def sqlite_execute(statement, *args, **kwargs):
        # SQLite cannot SET READ ONLY/statement_timeout; execute every real query.
        if str(statement).startswith("SET "):
            transaction_controls.append(str(statement))
            return None
        return await execute(statement, *args, **kwargs)

    @asynccontextmanager
    async def existing_session():
        yield db_session

    monkeypatch.setattr(db_session, "execute", sqlite_execute)
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: existing_session)
    value = await payload.snapshot("111111111111", "us-east-1")
    assert transaction_controls == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = '10s'"]
    assert value["selected_models"] == [model.canonical_model_id]
    assert value["required_keys"] == [{"account_id": "111111111111", "region": "us-east-1", "model_id": model.canonical_model_id}]
    assert len(value["evidence"]) == 1 and value["evidence"][0]["outcome"] == "proven"
    assert {d["region"] for d in value["destinations"]} == {"us-east-1"}
    assert await db_session.scalar(select(ModelProbeSlot.id)) is None


async def test_supervisor_uses_changed_platform_default(db_session, monkeypatch):
    from src.internal.persona_model_probe_service import _probe_profiles
    from src.shared.models.persona_models import PersonaPlatformDefault

    _enable(monkeypatch)
    persona = "agent-task-flow-supervisor"
    other = _probe_profiles(persona)[1].canonical_model_id
    db_session.add_all(
        [
            _destination(),
            PersonaPlatformDefault(
                persona_key=persona,
                compatibility_class="anthropic_messages",
                canonical_model_id=other,
            ),
        ]
    )
    await db_session.commit()
    result = await claim_probe(db_session, task_persona=persona)
    assert result.claimed and result.slot.canonical_model_id == other
    assert not (await claim_probe(db_session, task_persona=persona)).claimed


async def test_supervisor_does_not_invent_a_model_when_none_is_configured(db_session, monkeypatch):
    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    result = await claim_probe(db_session, task_persona="agent-task-flow-supervisor")
    assert not result.claimed and result.reason == "no_candidates"
    assert await db_session.scalar(select(ModelProbeSlot.id)) is None


@pytest.mark.asyncio
async def test_customer_destination_is_not_implicitly_consented_for_probing(db_session, monkeypatch):
    _enable(monkeypatch)
    customer = _destination()
    customer.id = "customer-destination"
    customer.account_id = "000000000001"
    customer.role_arn = "arn:aws:iam::000000000001:role/customer"
    customer.is_platform_registered = False
    customer.owner_org_id = "customer-org"
    customer.credential_id = "customer-credential"
    db_session.add_all([customer, _destination()])
    await db_session.commit()
    result = await claim_probe(db_session)
    assert result.claimed and result.slot.destination_id == "probe-destination"
    assert await db_session.scalar(select(ModelProbeSlot.id).where(ModelProbeSlot.destination_id == customer.id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disabled", "different_account", "malformed_region", "destination_retired"])
async def test_start_rechecks_admission_before_releasing_credentials(db_session, monkeypatch, change):
    _enable(monkeypatch)
    destination = _destination()
    if change == "malformed_region":
        destination.region = "x@evil.com"
    db_session.add(destination)
    await db_session.commit()
    claimed = await claim_probe(db_session)
    assert claimed.claimed and claimed.slot and claimed.lease_token
    if change == "disabled":
        monkeypatch.setenv("BG_MODEL_PROBE_ENABLED", "false")
    elif change == "different_account":
        monkeypatch.setenv("BG_PLATFORM_BEDROCK_ACCOUNT_ID", "222222222222")
    elif change == "destination_retired":
        destination.routing_capable = False
        await db_session.commit()
    with patch("src.internal.persona_model_probe_service.bedrock_destination_signer.get_credentials", new_callable=AsyncMock) as credentials:
        with pytest.raises(ProbeConflictError):
            await start_probe(
                db_session, slot_id=claimed.slot.id, lease_token=claimed.lease_token, request_shape_sha256=claimed.slot.expected_request_shape_sha256
            )
        credentials.assert_not_awaited()
    assert (await db_session.get(ModelProbeSlot, claimed.slot.id)).status == "reserved"


@pytest.mark.asyncio
async def test_claim_atomically_reserves_gateway_selected_candidate(db_session, monkeypatch):
    _enable(monkeypatch, slots=1, cycle_budget="0.01")
    db_session.add(_destination())
    await db_session.commit()

    first = await claim_probe(db_session)
    second = await claim_probe(db_session)

    assert first.claimed is True
    assert first.slot is not None
    assert first.lease_token is not None
    assert first.slot.lease_token_sha256 != first.lease_token
    assert len(first.slot.lease_token_sha256) == 64
    assert first.slot.destination_id == "probe-destination"
    assert len(first.slot.expected_request_shape_sha256) == 64
    assert second.claimed is False
    assert second.reason == "cycle_budget_exhausted"
    cycle = (await db_session.scalars(select(ModelProbeCycle))).one()
    assert cycle.reserved_usd == Decimal("0.010000")
    assert cycle.started_usd == Decimal("0.000000")


@pytest.mark.asyncio
async def test_active_cycle_adopts_a_raised_operator_ceiling_but_never_a_lowered_one(db_session, monkeypatch):
    """#7975: the cycle row froze the ceiling at creation; a raised budget/slots must apply the same day."""
    _enable(monkeypatch, slots=1, cycle_budget="0.01")
    db_session.add(_destination())
    await db_session.commit()
    assert (await claim_probe(db_session)).claimed is True
    assert (await claim_probe(db_session)).reason == "cycle_budget_exhausted"

    # Operator raises both controls (rendered ConfigMap -> Settings); the next claim is admitted.
    _enable(monkeypatch, slots=3, cycle_budget="0.03")
    raised = await claim_probe(db_session)
    assert raised.claimed is True
    cycle = (await db_session.scalars(select(ModelProbeCycle))).one()
    assert cycle.max_slots == 3
    assert cycle.budget_usd == Decimal("0.030000")
    assert cycle.reserved_usd == Decimal("0.020000")

    # A lowered configuration never shrinks the live envelope below what is already reserved.
    _enable(monkeypatch, slots=1, cycle_budget="0.01")
    lowered = await claim_probe(db_session)
    assert lowered.claimed is True  # third slot of the raised ceiling
    cycle = (await db_session.scalars(select(ModelProbeCycle))).one()
    assert cycle.max_slots == 3
    assert cycle.budget_usd == Decimal("0.030000")
    assert (await claim_probe(db_session)).reason == "cycle_budget_exhausted"


@pytest.mark.asyncio
async def test_operator_scope_selects_only_catalogue_models(db_session, monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", '["not-a-catalogue-model", "us.anthropic.claude-sonnet-4-6"]')
    db_session.add(_destination())
    await db_session.commit()
    claimed = await claim_probe(db_session)
    assert claimed.claimed and claimed.slot.canonical_model_id == "us.anthropic.claude-sonnet-4-6"
    assert (await claim_probe(db_session)).reason == "no_candidates"
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", '["not-a-catalogue-model"]')
    with patch("src.internal.persona_model_probe_service.bedrock_destination_signer.get_credentials", new_callable=AsyncMock) as credentials:
        with pytest.raises(ProbeConflictError, match="outside the configured"):
            await start_probe(
                db_session,
                slot_id=claimed.slot.id,
                lease_token=claimed.lease_token,
                request_shape_sha256=claimed.slot.expected_request_shape_sha256,
            )
        credentials.assert_not_awaited()
    assert (await db_session.get(ModelProbeSlot, claimed.slot.id)).status == "reserved"


@pytest.mark.asyncio
async def test_start_is_durable_before_credentials_are_released(db_session, monkeypatch):
    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    claimed = await claim_probe(db_session)
    assert claimed.slot is not None
    assert claimed.lease_token is not None

    async def _credentials(db, target, *, user_id):
        stored = await db.get(ModelProbeSlot, claimed.slot.id)
        assert stored.status == "started"
        cycle = await db.get(ModelProbeCycle, stored.cycle_id)
        assert cycle.started_usd == Decimal("0.010000")
        assert target.destination_id == "probe-destination"
        assert user_id == "model-invocability-probe"
        return DestinationCredentials(
            access_key_id="AKIA",
            secret_access_key="secret",
            session_token="token",
            expiration=datetime.now(UTC) + timedelta(minutes=10),
            region="us-east-1",
        )

    with patch(
        "src.internal.persona_model_probe_service.bedrock_destination_signer.get_credentials",
        side_effect=_credentials,
    ):
        started = await start_probe(
            db_session,
            slot_id=claimed.slot.id,
            lease_token=claimed.lease_token,
            request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        )
    assert started.slot.status == "started"


@pytest.mark.asyncio
async def test_complete_upserts_exact_key_and_identical_replay_is_idempotent(db_session, monkeypatch):
    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    claimed = await claim_probe(db_session)
    assert claimed.slot is not None
    assert claimed.lease_token is not None

    credentials = DestinationCredentials(
        access_key_id="AKIA",
        secret_access_key="secret",
        session_token="token",
        expiration=datetime.now(UTC) + timedelta(minutes=10),
        region="us-east-1",
    )
    with patch(
        "src.internal.persona_model_probe_service.bedrock_destination_signer.get_credentials",
        return_value=credentials,
    ):
        await start_probe(
            db_session,
            slot_id=claimed.slot.id,
            lease_token=claimed.lease_token,
            request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        )

    args = dict(
        slot_id=claimed.slot.id,
        lease_token=claimed.lease_token,
        outcome="proven",
        request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        provider_request_id="aws-request-1",
        error_code=None,
    )
    first = await complete_probe(db_session, **args)
    replay = await complete_probe(db_session, **args)
    evidence = (await db_session.scalars(select(ModelInvocabilityEvidence))).one()
    assert first.evidence_recorded is True
    assert replay.evidence_recorded is True
    assert evidence.account_id == "111111111111"
    assert evidence.request_shape_sha256 == claimed.slot.expected_request_shape_sha256
    assert evidence.provider_request_id == "aws-request-1"

    with pytest.raises(ProbeConflictError, match="different evidence"):
        await complete_probe(db_session, **{**args, "provider_request_id": "aws-request-2"})


@pytest.mark.asyncio
async def test_expired_started_slot_becomes_indeterminate_and_is_not_retried(db_session, monkeypatch):
    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    claimed = await claim_probe(db_session)
    assert claimed.slot is not None
    assert claimed.lease_token is not None
    credentials = DestinationCredentials(
        access_key_id="AKIA",
        secret_access_key="secret",
        session_token="token",
        expiration=datetime.now(UTC) + timedelta(minutes=10),
        region="us-east-1",
    )
    with patch(
        "src.internal.persona_model_probe_service.bedrock_destination_signer.get_credentials",
        return_value=credentials,
    ):
        await start_probe(
            db_session,
            slot_id=claimed.slot.id,
            lease_token=claimed.lease_token,
            request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        )
    claimed.slot.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()

    with pytest.raises(ProbeConflictError, match="will not be retried"):
        await complete_probe(
            db_session,
            slot_id=claimed.slot.id,
            lease_token=claimed.lease_token,
            outcome="error",
            request_shape_sha256=claimed.slot.expected_request_shape_sha256,
            provider_request_id=None,
            error_code="timeout",
        )
    assert (await db_session.get(ModelProbeSlot, claimed.slot.id)).status == "indeterminate"
    next_claim = await claim_probe(db_session)
    assert next_claim.slot is not None
    assert next_claim.slot.canonical_model_id != claimed.slot.canonical_model_id


@pytest.mark.asyncio
async def test_expired_reservation_moves_to_next_candidate_without_unique_collision(db_session, monkeypatch):
    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    first = await claim_probe(db_session)
    assert first.slot is not None
    first.slot.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()

    second = await claim_probe(db_session)
    assert second.slot is not None
    assert first.slot.status == "expired"
    assert second.slot.canonical_model_id != first.slot.canonical_model_id


@pytest.mark.asyncio
async def test_no_request_emitted_completes_without_fabricating_evidence(db_session, monkeypatch):
    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    claimed = await claim_probe(db_session)
    assert claimed.slot is not None
    assert claimed.lease_token is not None
    credentials = DestinationCredentials(
        access_key_id="AKIA",
        secret_access_key="secret",
        session_token="token",
        expiration=datetime.now(UTC) + timedelta(minutes=10),
        region="us-east-1",
    )
    with patch(
        "src.internal.persona_model_probe_service.bedrock_destination_signer.get_credentials",
        return_value=credentials,
    ):
        await start_probe(
            db_session,
            slot_id=claimed.slot.id,
            lease_token=claimed.lease_token,
            request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        )
    result = await complete_probe(
        db_session,
        slot_id=claimed.slot.id,
        lease_token=claimed.lease_token,
        outcome="error",
        request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        provider_request_id=None,
        error_code="no_request_emitted.Error",
    )
    assert result.slot.status == "completed"
    assert result.evidence_recorded is False
    assert await db_session.scalar(select(ModelInvocabilityEvidence)) is None


@pytest.mark.asyncio
async def test_routes_forbid_worker_selected_target_and_default_to_no_work(db_session, monkeypatch):
    monkeypatch.delenv("BG_MODEL_PROBE_ENABLED", raising=False)
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[verify_model_probe_irsa] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/internal/v1/persona-model-probes/claim", json={})
        forbidden_target = await client.post(
            "/internal/v1/persona-model-probes/claim",
            json={"model_id": "attacker-model", "destination_id": "attacker-destination"},
        )
    assert response.status_code == 200
    assert response.json() == {
        "claimed": False,
        "task_probe_json": None,
        "reason": "disabled",
        "slot_id": None,
        "lease_token": None,
        "model_id": None,
        "compatibility_class": None,
        "harness_contract_revision": None,
        "expected_request_shape_sha256": None,
        "max_budget_usd": None,
        "timeout_seconds": None,
        "lease_expires_at": None,
    }
    assert forbidden_target.status_code == 422


@pytest.mark.asyncio
async def test_shared_secret_cannot_access_probe_routes(db_session, monkeypatch):
    monkeypatch.setenv("BG_INTERNAL_API_KEY", "legacy-secret")
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/internal/v1/persona-model-probes/claim",
            json={},
            headers={"X-Internal-Api-Key": "legacy-secret"},
        )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "irsa_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "principal",
    [
        "scaledjob-worker",
        "authority-worker",
        "agent-codex-reviewer",
        "deploy-runner",
    ],
)
async def test_other_internal_irsa_principal_cannot_release_probe_credentials(principal):
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/internal/v1/persona-model-probes/claim",
            "headers": [],
            "query_string": b"",
            "scheme": "https",
            "server": ("test", 443),
            "client": ("127.0.0.1", 1),
        }
    )

    async def _verified_as_other_principal(request, **_kwargs):
        request.state.token_context = SimpleNamespace(
            user_id=principal,
            agent_registry_id=principal,
            org_id="__platform__",
            scope="internal",
        )

    with (
        patch(
            "src.internal.persona_model_probe_routes.verify_internal_or_irsa",
            new=AsyncMock(side_effect=_verified_as_other_principal),
        ),
        pytest.raises(HTTPException) as exc,
    ):
        await verify_model_probe_irsa(request, x_caller_identity="arn:aws:sts::111111111111:assumed-role/deploy/run")
    assert exc.value.status_code == 403
    assert exc.value.detail["error"] == "probe_worker_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("display_name", ["persona-model-probe", "renamed-probe"])
async def test_dedicated_probe_irsa_is_the_only_accepted_principal(display_name):
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/internal/v1/persona-model-probes/claim",
            "headers": [],
            "query_string": b"",
            "scheme": "https",
            "server": ("test", 443),
            "client": ("127.0.0.1", 1),
        }
    )

    async def _verified_as_probe(request, **_kwargs):
        from src.auth.agent_registry import agent_entry_to_token_context

        request.state.token_context = agent_entry_to_token_context(
            {
                "agent_id": "persona-model-probe",
                "agent_name": display_name,
                "org_id": "__platform__",
                "team_id": "__agents__",
                "scope": "internal",
            }
        )

    with patch(
        "src.internal.persona_model_probe_routes.verify_internal_or_irsa",
        new=AsyncMock(side_effect=_verified_as_probe),
    ):
        await verify_model_probe_irsa(
            request,
            x_caller_identity="arn:aws:sts::111111111111:assumed-role/persona-model-probe/session",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_registry_id", "org_id", "scope"),
    [
        ("tenant-generated-uuid", "__platform__", "internal"),
        ("persona-model-probe", "tenant-org", "internal"),
        ("persona-model-probe", "__platform__", "shared"),
    ],
)
async def test_probe_name_lookalike_cannot_release_credentials(agent_registry_id, org_id, scope):
    """A matching mutable agent_name is not the dedicated probe identity."""
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/internal/v1/persona-model-probes/claim",
            "headers": [],
            "query_string": b"",
            "scheme": "https",
            "server": ("test", 443),
            "client": ("127.0.0.1", 1),
        }
    )

    async def _verified_as_lookalike(request, **_kwargs):
        request.state.token_context = SimpleNamespace(
            user_id=f"iam-agent:{agent_registry_id}",
            auth_source="iam",
            agent_registry_id=agent_registry_id,
            org_id=org_id,
            scope=scope,
        )

    with (
        patch(
            "src.internal.persona_model_probe_routes.verify_internal_or_irsa",
            new=AsyncMock(side_effect=_verified_as_lookalike),
        ),
        pytest.raises(HTTPException) as exc,
    ):
        await verify_model_probe_irsa(
            request,
            x_caller_identity="arn:aws:sts::111111111111:assumed-role/lookalike/session",
        )
    assert exc.value.status_code == 403
    assert exc.value.detail["error"] == "probe_worker_required"


@pytest.mark.asyncio
async def test_forged_lease_token_cannot_start_or_replay_completion(db_session, monkeypatch):
    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    claimed = await claim_probe(db_session)
    assert claimed.slot is not None
    assert claimed.lease_token is not None

    with pytest.raises(ProbeConflictError) as start_exc:
        await start_probe(
            db_session,
            slot_id=claimed.slot.id,
            lease_token="forged-token" * 4,
            request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        )
    assert start_exc.value.reason == "invalid_lease_token"
    assert (await db_session.get(ModelProbeSlot, claimed.slot.id)).status == "reserved"

    credentials = DestinationCredentials(
        access_key_id="AKIA",
        secret_access_key="secret",
        session_token="token",
        expiration=datetime.now(UTC) + timedelta(minutes=10),
        region="us-east-1",
    )
    with patch(
        "src.internal.persona_model_probe_service.bedrock_destination_signer.get_credentials",
        return_value=credentials,
    ):
        await start_probe(
            db_session,
            slot_id=claimed.slot.id,
            lease_token=claimed.lease_token,
            request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        )

    completion = dict(
        slot_id=claimed.slot.id,
        lease_token=claimed.lease_token,
        outcome="proven",
        request_shape_sha256=claimed.slot.expected_request_shape_sha256,
        provider_request_id="aws-request-token-test",
        error_code=None,
    )
    await complete_probe(db_session, **completion)
    with pytest.raises(ProbeConflictError) as replay_exc:
        await complete_probe(db_session, **{**completion, "lease_token": "forged-token" * 4})
    assert replay_exc.value.reason == "invalid_lease_token"


def test_task_profiles_match_worker_and_do_not_change_legacy_cycle():
    import hashlib

    from src.internal.persona_model_probe_service import _cycle_key
    from src.tasks.personas import TASK_PERSONAS

    worker = Path(__file__).parents[3] / "agent-factory/agent/src/invocability-probe/task-profiles.json"
    profiles = json.loads(worker.read_text())
    for persona, profile in TASK_PERSONAS.items():
        assert profiles[persona] == {
            "revision": profile.harness_contract_revision,
            "body": profile.probe_json,
            "digest": profile.request_shape_sha256,
            **({"transport": "openai_responses"} if profile.compatibility_class == "codex-sdk" else {}),
        }
        assert profile.probe_body.get("max_tokens", profile.probe_body.get("max_output_tokens")) in (16, 64, 128)
    legacy = json.loads((Path(__file__).parents[2] / "src/admin/persona_models/request-shape-manifest.json").read_text())
    fingerprint = hashlib.sha256(json.dumps(legacy["models"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert _cycle_key(datetime(2026, 9, 26, tzinfo=UTC)) == f"2026-09-26:{fingerprint}"


@pytest.mark.asyncio
async def test_task_probe_opt_in_shares_legacy_spend_envelope(db_session, monkeypatch):
    from src.tasks.personas import TASK_PERSONAS

    _enable(monkeypatch, slots=2, cycle_budget="0.02")
    db_session.add(_destination())
    await db_session.commit()
    legacy = await claim_probe(db_session)
    task = await claim_probe(db_session, task_persona="agent-task-cyber")
    assert legacy.slot.compatibility_class == "claude-agent-sdk"
    assert task.slot.compatibility_class == "anthropic_messages"
    assert task.slot.expected_request_shape_sha256 == TASK_PERSONAS["agent-task-cyber"].request_shape_sha256
    assert task.slot.cycle_id == legacy.slot.cycle_id
    assert (await claim_probe(db_session, task_persona="agent-task-investigator")).reason == "cycle_budget_exhausted"
    cycle = (await db_session.scalars(select(ModelProbeCycle))).one()
    assert cycle.reserved_usd == Decimal("0.02")


@pytest.mark.asyncio
@pytest.mark.parametrize("persona", ["agent-task-investigator", "agent-task-cyber", "agent-task-claude-developer", "agent-task-codex-developer"])
async def test_task_probe_exact_profile_and_deduplication(db_session, monkeypatch, persona):
    from src.tasks.personas import TASK_PERSONAS

    _enable(monkeypatch)
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", '["us.anthropic.claude-sonnet-4-6"]')
    db_session.add(_destination())
    await db_session.commit()
    task = await claim_probe(db_session, task_persona=persona)
    assert task.slot.harness_contract_revision == TASK_PERSONAS[persona].harness_contract_revision
    assert (await claim_probe(db_session, task_persona=persona)).reason == "no_candidates"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "persona",
    [
        "agent-task-cyber",
        "agent-task-gpt-developer",
        "agent-task-gpt-architect",
        "agent-task-gpt-product",
        "agent-task-gpt-pm",
        "agent-task-gpt-intent-refinement",
    ],
)
async def test_claim_route_explicit_task_profile_returns_exact_body(db_session, monkeypatch, persona):
    from src.tasks.personas import TASK_PERSONAS

    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    app = FastAPI()
    app.include_router(router)

    async def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[verify_model_probe_irsa] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        rejected = await client.post("/internal/v1/persona-model-probes/claim", json={"task_persona": "unknown"})
        response = await client.post("/internal/v1/persona-model-probes/claim", json={"task_persona": persona})
    assert rejected.status_code == 422
    assert response.status_code == 200
    assert response.json()["task_probe_json"] == TASK_PERSONAS[persona].probe_json


@pytest.mark.asyncio
@pytest.mark.parametrize("persona", ["agent-task-gpt-developer", "agent-task-gpt-intent-refinement"])
async def test_codex_task_probe_reserves_only_codex_model_and_exact_profile(db_session, monkeypatch, persona):
    from src.tasks.personas import TASK_PERSONAS

    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    result = await claim_probe(db_session, task_persona=persona)
    assert result.claimed
    assert result.slot.compatibility_class == "codex-sdk"
    assert result.slot.canonical_model_id in {
        model.canonical_model_id for model in PLATFORM_MODEL_CATALOGUE if model.compatibility_class == "codex-sdk"
    }
    assert result.slot.harness_contract_revision == TASK_PERSONAS[persona].harness_contract_revision
    assert result.slot.expected_request_shape_sha256 == TASK_PERSONAS[persona].request_shape_sha256
    assert len((await db_session.scalars(select(ModelProbeCycle))).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "persona",
    [
        "agent-codex-developer",
        "agent-codex-reviewer",
        "agent-codex-architect",
        "agent-codex-product",
        "agent-codex-pm",
        "agent-codex-intent-refinement",
    ],
)
async def test_native_claim_is_separate_from_task_registration(db_session, monkeypatch, persona):
    from src.admin.persona_models.native_probe_contract import NATIVE_PROBE_REVISION, native_request_shape
    from src.tasks.personas import TASK_PERSONAS

    assert persona not in TASK_PERSONAS
    _enable(monkeypatch)
    db_session.add(_destination())
    await db_session.commit()
    app = FastAPI()
    app.include_router(router)

    async def database():
        yield db_session

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[verify_model_probe_irsa] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for body in [
            {"task_persona": persona},
            {"native_persona": "agent-task-gpt-developer"},
            {"native_persona": persona, "task_persona": "agent-task-gpt-developer"},
        ]:
            assert (await client.post("/internal/v1/persona-model-probes/claim", json=body)).status_code == 422
        response = await client.post("/internal/v1/persona-model-probes/claim", json={"native_persona": persona})
    assert response.status_code == 200, response.text
    claim = response.json()
    assert claim["claimed"]
    assert claim["task_probe_json"] is None
    assert claim["compatibility_class"] == "codex-sdk"
    assert claim["harness_contract_revision"] == NATIVE_PROBE_REVISION
    assert claim["expected_request_shape_sha256"] == native_request_shape(persona, claim["model_id"])


@pytest.fixture(autouse=True)
def sqlite_routing_lock(monkeypatch):
    # These tests use SQLite; PostgreSQL owns the real transaction advisory lock.
    # Keep all callers on the same canonical lock seam.
    lock = AsyncMock()
    monkeypatch.setattr("src.admin.bedrock_routing.revisions.serialize_writes", lock)
    return lock


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed,claimed", [([], True), (["openai.gpt-6-sol"], False)])
async def test_native_model_selector_only_narrows_server_allowlist(db_session, monkeypatch, allowed, claimed):
    _enable(monkeypatch, slots=1)
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", json.dumps(allowed))
    db_session.add(_destination())
    await db_session.commit()
    result = await claim_probe(db_session, native_persona="agent-codex-developer", native_model="openai.gpt-6-luna")
    assert result.claimed is claimed
    if claimed:
        assert result.slot.canonical_model_id == "openai.gpt-6-luna"
    else:
        assert await db_session.scalar(select(ModelProbeSlot.id)) is None


@pytest.mark.asyncio
async def test_unknown_native_model_is_rejected_by_http_without_reserving(db_session):
    app = FastAPI()
    app.include_router(router)

    async def database():
        yield db_session

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[verify_model_probe_irsa] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/internal/v1/persona-model-probes/claim",
            json={
                "native_persona": "agent-codex-developer",
                "native_model": "unregistered-model",
            },
        )
    assert response.status_code == 422
    assert await db_session.scalar(select(ModelProbeSlot.id)) is None
