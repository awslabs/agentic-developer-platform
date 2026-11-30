"""Normal installation prepares an inert identity without a human session."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from src.admin.persona_models.prepare_installer_probe_destination import validate
from src.admin.persona_models.probe_destination import destination_identity
from src.admin.persona_models.probe_destination_setup import ProbeDestinationConflictError, prepare_destination
from src.shared.models.audit import AuditLog
from src.shared.models.bedrock_routing import BedrockAccountMapping, BedrockDestinationRegistry
from src.shared.models.persona_model_catalogue import ModelInvocabilityEvidence, ModelProbeSlot

ACCOUNT = "111111111111"
INSTALLER = {
    "kind": "canonical_deployment",
    "principal_arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/operator/session",
    "source_sha": "a" * 40,
}


@pytest.fixture(autouse=True)
def routing_lock(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("src.admin.persona_models.probe_destination_setup.routing_revisions.serialize_writes", AsyncMock())


async def prepare(db):
    return await prepare_destination(db, account=ACCOUNT, region="us-east-1", environment="test", actor_id=None, installer=INSTALLER)


async def test_installer_identity_is_inert_audited_and_idempotent(db_session):
    result = await prepare(db_session)
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    assert row.registered_by_user_id is None
    assert row.owner_org_id is row.credential_id is row.verified_at is None
    assert row.is_platform_registered and not row.routing_capable
    assert result["external_id"] == "adp-platform:" + row.id
    assert result["qualification_required"] is True and result["routing_ready"] is False
    assert await prepare(db_session) == result
    events = list(await db_session.scalars(select(AuditLog)))
    assert len(events) == 1 and events[0].actor_id is None
    assert events[0].details["installer"] == INSTALLER
    for model in (ModelInvocabilityEvidence, ModelProbeSlot, BedrockAccountMapping):
        assert list(await db_session.scalars(select(model))) == []


async def test_installer_retains_existing_human_registration_and_verification(db_session):
    result = await prepare_destination(db_session, account=ACCOUNT, region="us-east-1", environment="test", actor_id="real-admin")
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    row.routing_capable, row.verified_at = True, datetime.now(UTC)
    await db_session.commit()
    verified = row.verified_at
    assert (await prepare(db_session))["routing_ready"] is True
    assert row.registered_by_user_id == "real-admin" and row.verified_at == verified
    events = list(await db_session.scalars(select(AuditLog)))
    assert len(events) == 1 and events[0].actor_id == "real-admin" and "installer" not in events[0].details


@pytest.mark.parametrize("change", ["account_id", "region", "role_arn", "label", "credential_id", "ownership"])
async def test_installer_never_adopts_changed_identity(db_session, change):
    result = await prepare(db_session)
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    if change == "ownership":
        row.owner_org_id, row.is_platform_registered = "tenant", False
    else:
        setattr(row, change, "changed")
    await db_session.commit()
    with pytest.raises(ProbeDestinationConflictError):
        await prepare(db_session)
    assert getattr(row, change) == "changed" if change != "ownership" else row.owner_org_id == "tenant"


async def test_installer_refuses_same_role_registered_under_another_id(db_session):
    result = await prepare(db_session)
    row = await db_session.get(BedrockDestinationRegistry, result["destination_id"])
    row.id = "existing-owner"
    await db_session.commit()
    with pytest.raises(ProbeDestinationConflictError):
        await prepare(db_session)
    assert len(list(await db_session.scalars(select(BedrockDestinationRegistry)))) == 1


@pytest.mark.parametrize("actor,installer", [(None, None), ("human", INSTALLER)])
async def test_preparation_cannot_mix_or_omit_audit_attribution(db_session, actor, installer):
    with pytest.raises(ValueError, match="attribution"):
        await prepare_destination(db_session, account=ACCOUNT, region="us-east-1", environment="test", actor_id=actor, installer=installer)
    assert list(await db_session.scalars(select(BedrockDestinationRegistry))) == []


def test_installer_requires_bound_account_region_source_and_operator():
    args = SimpleNamespace(account=ACCOUNT, region="us-east-1", source_sha="a" * 40, operator_arn=INSTALLER["principal_arn"])
    settings = SimpleNamespace(platform_bedrock_account_id=ACCOUNT, aws_region="us-east-1")
    validate(args, settings)
    assert destination_identity(ACCOUNT, "us-east-1", "test")[0]
    for name, value in (
        ("account", "222222222222"),
        ("region", "us-west-2"),
        ("source_sha", "main"),
        ("operator_arn", "arn:aws:sts::222222222222:assumed-role/operator/session"),
    ):
        changed = SimpleNamespace(**{**vars(args), name: value})
        with pytest.raises(ValueError):
            validate(changed, settings)
