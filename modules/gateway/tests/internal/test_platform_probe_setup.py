"""First install never needs a forged verification row or a provider probe outside its slot."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import select

from src.admin.persona_models.probe_destination import bootstrap_probe_credentials, destination_identity
from src.admin.persona_models.probe_destination_routes import prepare_probe_destination
from src.internal.persona_model_probe_service import ProbeConflictError, claim_probe, complete_probe, start_probe
from src.proxy.bedrock_routing import BedrockRoutingResolver
from src.shared.models.audit import AuditLog
from src.shared.models.bedrock_routing import BedrockAccountMapping, BedrockDestinationRegistry
from src.shared.models.organization import Organization, User
from src.shared.models.persona_model_catalogue import ModelInvocabilityEvidence
from src.shared.models.persona_models import PersonaModelPolicySetting, PersonaPlatformDefault
from src.shared.schemas.auth import TokenContext
from tests.internal.test_persona_model_probe_routes import _enable


async def prepare(db, monkeypatch):
    _enable(monkeypatch, slots=1, cycle_budget="0.30", attempt_budget="0.30")
    monkeypatch.setenv("BG_MODEL_PROBE_MODEL_ALLOWLIST", '["openai.gpt-6-luna"]')
    db.add(Organization(id="tenant", name="Tenant"))
    db.add(User(id="admin", cognito_sub="admin-sub", org_id="tenant", team_id="", email="admin@example.test"))
    await db.commit()
    context = TokenContext(
        user_id="admin-sub", org_id="tenant", team_id="", department_id="", account_type="human", is_admin=True, expires_at=date(2099, 1, 1)
    )
    response = Response()
    result = await prepare_probe_destination("test", response, context, db)
    assert response.headers["cache-control"] == "no-store"
    return context, result


@pytest.mark.asyncio
async def test_registration_is_inert_idempotent_and_does_not_adopt_connections(db_session, monkeypatch):
    context, result = await prepare(db_session, monkeypatch)
    assert result["routing_ready"] is False
    assert result["qualification_required"] is True
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    assert row.verified_at is None and row.routing_capable is False
    assert row.owner_org_id is row.credential_id is None
    assert await prepare_probe_destination("test", Response(), context, db_session) == result
    assert len((await db_session.scalars(select(AuditLog).where(AuditLog.event_type == "platform_model_probe_destination_prepared"))).all()) == 1
    assert (await claim_probe(db_session)).claimed is False  # No general/Claude bootstrap.
    row.owner_org_id, row.is_platform_registered, row.credential_id = "tenant", False, "existing-connection"
    await db_session.commit()
    with pytest.raises(HTTPException) as error:
        await prepare_probe_destination("test", Response(), context, db_session)
    assert error.value.status_code == 409
    assert (await claim_probe(db_session, native_persona="agent-codex-developer")).claimed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["proven", "error"])
async def test_only_confirmed_paid_native_probe_makes_pending_destination_ready(db_session, monkeypatch, outcome):
    context, result = await prepare(db_session, monkeypatch)
    setting = PersonaModelPolicySetting(compatibility_class="codex-sdk", enforcement_posture="enforcing", revision=3, posture_revision=2)
    db_session.add(setting)
    await db_session.commit()
    before_target = await BedrockRoutingResolver().resolve(db_session, context)
    issued = []

    async def credentials(destination, slot):
        # Spend is durable before any credentials can be released.
        assert slot.status == "started" and slot.paid_attempt_started_at is not None
        issued.append(slot.id)
        return SimpleNamespace()

    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", credentials)
    claim = await claim_probe(db_session, native_persona="agent-codex-developer")
    assert claim.claimed and claim.slot.canonical_model_id == "openai.gpt-6-luna"
    await start_probe(db_session, slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=claim.slot.expected_request_shape_sha256)
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    assert not row.is_usable_for_routing
    await complete_probe(
        db_session,
        slot_id=claim.slot.id,
        lease_token=claim.lease_token,
        outcome=outcome,
        request_shape_sha256=claim.slot.expected_request_shape_sha256,
        provider_request_id="provider-1",
        error_code=None,
    )
    assert row.is_usable_for_routing is (outcome == "proven")
    after_target = await BedrockRoutingResolver().resolve(db_session, context)
    assert before_target == after_target
    assert after_target.rung == "platform" and after_target.destination_id is None
    assert (await db_session.scalars(select(BedrockAccountMapping))).all() == []
    assert setting.active_default_model_id is setting.candidate_default_model_id is None
    assert setting.revision == 3 and setting.posture_revision == 2 and setting.enforcement_posture == "enforcing"
    assert (await db_session.scalars(select(PersonaPlatformDefault))).all() == []
    evidence = (await db_session.scalars(select(ModelInvocabilityEvidence))).all()
    assert len(evidence) == 1
    assert evidence[0].canonical_model_id == "openai.gpt-6-luna" and evidence[0].outcome == outcome
    assert evidence[0].request_shape_sha256 == claim.slot.expected_request_shape_sha256
    assert len(issued) == 1
    assert (await claim_probe(db_session, native_persona="agent-codex-developer")).claimed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("qualified", [False, True])
async def test_pending_credentials_use_exact_model_session_policy(db_session, monkeypatch, qualified):
    _, result = await prepare(db_session, monkeypatch)
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    if qualified:
        row.routing_capable, row.verified_at = True, datetime.now(UTC)
        await db_session.commit()
    import json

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
    slot = SimpleNamespace(canonical_model_id="openai.gpt-6-luna", region="us-east-1", account_id="111111111111", id="slot")
    await bootstrap_probe_credentials(row, slot)
    policy = json.loads(calls[0]["session_policy"])
    assert policy["Statement"][0]["Action"] == "bedrock:InvokeModel"
    assert len(policy["Statement"][0]["Resource"]) == 5
    assert all("*" not in resource for resource in policy["Statement"][0]["Resource"])
    assert calls[0]["external_id"] == "adp-platform:" + result["destination_id"]
    assert calls[0]["role_arn"] == destination_identity("111111111111", "us-east-1", "test")[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "updated", "account_configuration"])
async def test_destination_change_during_paid_probe_cannot_restore_routing(db_session, monkeypatch, change):
    _, result = await prepare(db_session, monkeypatch)
    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", AsyncMock(return_value=SimpleNamespace()))
    claim = await claim_probe(db_session, native_persona="agent-codex-developer")
    await start_probe(db_session, slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=claim.slot.expected_request_shape_sha256)
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    if change == "removed":
        await db_session.delete(row)
    elif change == "updated":
        row.updated_at = datetime.now(UTC)
    else:
        monkeypatch.setenv("BG_PLATFORM_BEDROCK_ACCOUNT_ID", "222222222222")
    await db_session.commit()
    with pytest.raises(ProbeConflictError, match="Destination changed"):
        await complete_probe(
            db_session,
            slot_id=claim.slot.id,
            lease_token=claim.lease_token,
            outcome="proven",
            request_shape_sha256=claim.slot.expected_request_shape_sha256,
            provider_request_id="provider-1",
            error_code=None,
        )
    assert not row.is_usable_for_routing
    assert claim.slot.status == "started"  # No invented cancellation or spend release.


@pytest.mark.asyncio
async def test_ordinary_member_cannot_create_platform_probe_destination(db_session, monkeypatch):
    context, _ = await prepare(db_session, monkeypatch)
    from src.admin.exceptions import AccessDeniedError

    with pytest.raises(AccessDeniedError):
        await prepare_probe_destination("other", Response(), context.model_copy(update={"is_admin": False}), db_session)
    assert len((await db_session.scalars(select(BedrockDestinationRegistry))).all()) == 1


@pytest.fixture(autouse=True)
def sqlite_routing_lock(monkeypatch):
    # These tests use SQLite; PostgreSQL owns the real transaction advisory lock.
    # Keep all callers on the same canonical lock seam.
    lock = AsyncMock()
    monkeypatch.setattr("src.admin.bedrock_routing.revisions.serialize_writes", lock)
    return lock


@pytest.mark.asyncio
async def test_qualified_dedicated_destination_keeps_model_scoped_credentials(db_session, monkeypatch):
    _, result = await prepare(db_session, monkeypatch)
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    row.routing_capable, row.verified_at = True, datetime.now(UTC)
    await db_session.commit()
    scoped, ordinary = AsyncMock(return_value=SimpleNamespace()), AsyncMock()
    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", scoped)
    monkeypatch.setattr("src.internal.persona_model_probe_service.bedrock_destination_signer.get_credentials", ordinary)
    claim = await claim_probe(db_session, native_persona="agent-codex-developer", native_model="openai.gpt-6-luna")
    await start_probe(db_session, slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=claim.slot.expected_request_shape_sha256)
    scoped.assert_awaited_once()
    ordinary.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["model", "revision", "region"])
async def test_pending_invalid_contract_refuses_before_paid_start(db_session, monkeypatch, change):
    _, result = await prepare(db_session, monkeypatch)
    claim = await claim_probe(db_session, native_persona="agent-codex-developer", native_model="openai.gpt-6-luna")
    if change == "model":
        claim.slot.canonical_model_id = "openai.gpt-6.1-sol"
    elif change == "revision":
        claim.slot.harness_contract_revision = "old"
    else:
        claim.slot.region = "eu-west-1"
    await db_session.commit()
    scoped = AsyncMock()
    monkeypatch.setattr("src.internal.persona_model_probe_service.bootstrap_probe_credentials", scoped)
    with pytest.raises(ProbeConflictError):
        await start_probe(
            db_session, slot_id=claim.slot.id, lease_token=claim.lease_token, request_shape_sha256=claim.slot.expected_request_shape_sha256
        )
    assert claim.slot.status == "reserved" and claim.slot.paid_attempt_started_at is None
    scoped.assert_not_awaited()
