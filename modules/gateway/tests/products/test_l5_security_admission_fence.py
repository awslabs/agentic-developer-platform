"""Prepared Security authority is checked again at the atomic admission boundary."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from l5_services.admission import persist_admission
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration
from l5_services.models.receipt import RunReceipt
from l5_services.models.run import Run
from l5_services.models.work import Work
from sqlalchemy import func, select

from src.auth.l5_delegation import issue_l5_work_delegation
from src.auth.l5_security_admission import require_current_security_admission
from src.products.models import ProductSourceBinding
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation, UserCredential
from tests.products import test_l5_owner_delegation as consent_fixtures

consent_fixture = consent_fixtures.consent_fixture
l5_owner = consent_fixtures.l5_owner


@pytest.fixture
async def prepared_security(consent_fixture, test_client, db_session, l5_owner, monkeypatch):
    fixture = consent_fixture
    configuration, version = fixture["configurations"]["security"]
    mapping = ChannelTenantMap(org_id=l5_owner.org_id, provider="github", provider_scope_id="fixture-org", installation_id="17")
    db_session.add(mapping)
    await db_session.flush()
    source = {
        **fixture["reference"],
        "source_connection_id": mapping.id,
        "record_type": "repository_commit",
        "record_id": "27",
        "record_revision": "a" * 40,
    }
    source_binding = ProductSourceBinding(
        tenant_id=l5_owner.org_id,
        project_id=fixture["project_id"],
        kind="repository",
        provider="github",
        installation_id=mapping.id,
        namespace="fixture-org",
        native_id="27",
        desired={"source_revision": "a" * 40},
        observed={"source_revision": "a" * 40},
        status="healthy",
    )
    db_session.add(source_binding)
    version.settings = {**version.settings, "source_refs": [source]}
    await db_session.commit()
    monkeypatch.setattr("src.products.source_routes.assert_installation_owned_by", AsyncMock())
    response, _, _, _ = await consent_fixtures.request_grant(test_client, fixture["path"] + "/security")
    assert response.status_code == 200, response.text
    parent = await db_session.get(CredentialServiceDelegation, response.json()["delegation_id"])
    scope = {
        "tenant_id": l5_owner.org_id,
        "product_id": fixture["product_id"],
        "project_id": fixture["project_id"],
        "relationship_revision": "1",
        "owner_id": l5_owner.user_id,
        "visibility": "only_me",
    }
    binding = Binding(
        tenant_id=l5_owner.org_id,
        binding_id=str(uuid4()),
        configuration_id=configuration.configuration_id,
        product_id=fixture["product_id"],
        project_id=fixture["project_id"],
        service_id="security",
        scope=scope,
        revision=1,
        generation=1,
        state="ready",
        ownership="managed",
        connection_ref=fixture["reference"],
        connection_key="a" * 64,
        readiness=[],
        gaps=[],
    )
    db_session.add(binding)
    await db_session.commit()
    grant = await issue_l5_work_delegation(
        db_session,
        l5_owner,
        parent,
        fixture["credential"],
        binding,
        fixture["reference"],
        [source],
        "code_review",
        600,
        "submit",
        "security_fence_prepared_0001",
    )
    await db_session.commit()
    run_id, now = str(uuid4()), datetime.now(UTC)
    run = Run(
        tenant_id=l5_owner.org_id,
        run_id=run_id,
        product_id=fixture["product_id"],
        project_id=fixture["project_id"],
        service_id="security",
        configuration_id=configuration.configuration_id,
        configuration_revision=1,
        binding_id=binding.binding_id,
        binding_generation=1,
        trigger_id="manual",
        input={"capability": "code_review", "sources": [deepcopy(source)]},
        admission={
            "scope": deepcopy(scope),
            "connection_ref": deepcopy(fixture["reference"]),
            "delegation_id": grant.id,
            "delegation_version": grant.revision,
        },
        deadline_at=now + timedelta(seconds=300),
    )
    receipt = RunReceipt(
        tenant_id=run.tenant_id,
        product_id=run.product_id,
        project_id=run.project_id,
        service_id="security",
        actor_id=l5_owner.user_id,
        operation="submit",
        idempotency_key="security_fence_prepared_0001",
        request_hash="b" * 64,
        run_id=run_id,
        expires_at=run.deadline_at,
    )
    work = Work(tenant_id=run.tenant_id, work_id=str(uuid4()), run_id=run_id, kind="execute", generation=1, step=0, due_at=now)
    return SimpleNamespace(
        run=run,
        receipt=receipt,
        work=work,
        grant=grant,
        parent=parent,
        source_binding=source_binding,
        binding=binding,
        credential=fixture["credential"],
    )


async def admission_counts(sessions):
    async with sessions() as reader:
        return [await reader.scalar(select(func.count()).select_from(model)) for model in (Run, RunReceipt, Work)]


async def test_unchanged_prepared_authority_commits_all_execution_rows(db_session, db_session_factory, prepared_security):
    fixture = prepared_security
    await persist_admission(db_session, fixture.run, fixture.receipt, fixture.work, admission_guard=require_current_security_admission)
    assert await admission_counts(db_session_factory) == [1, 1, 1]


@pytest.mark.parametrize(
    "change",
    [
        "parent_revoked",
        "parent_expired",
        "child_revoked",
        "child_revision",
        "child_operations",
        "source_repin",
        "source_unlinked",
        "binding_generation",
        "connection_changed",
        "configuration_revision",
    ],
)
async def test_changed_authority_after_preparation_cannot_commit(db_session, db_session_factory, prepared_security, change):
    fixture = prepared_security
    # Preparation retains old objects in this session. A different transaction
    # changes current authority before the final admission fence reads it again.
    async with db_session_factory() as writer:
        if change.startswith("parent_"):
            row = await writer.get(CredentialServiceDelegation, fixture.parent.id)
            if change == "parent_revoked":
                row.revoked_at = datetime.now(UTC)
            else:
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif change.startswith("child_"):
            row = await writer.get(CredentialServiceDelegation, fixture.grant.id)
            if change == "child_revoked":
                row.revoked_at = datetime.now(UTC)
            elif change == "child_revision":
                row.revision += 1
            else:
                row.operations = ["source:read"]
        elif change.startswith("source_"):
            row = await writer.get(ProductSourceBinding, (fixture.run.tenant_id, fixture.source_binding.id))
            if change == "source_repin":
                row.desired = {"source_revision": "b" * 40}
                row.observed = {"source_revision": "b" * 40}
            else:
                row.unlinked_at = datetime.now(UTC)
                row.status = "unlinked"
        elif change == "binding_generation":
            row = await writer.get(Binding, (fixture.run.tenant_id, fixture.binding.binding_id))
            row.generation += 1
        elif change == "connection_changed":
            row = await writer.get(UserCredential, fixture.credential.id)
            row.aws_verified_version_id = "changed-version"
        else:
            row = await writer.get(Configuration, (fixture.run.tenant_id, fixture.run.configuration_id))
            row.current_revision += 1
        await writer.commit()
    with pytest.raises(HTTPException) as rejected:
        await persist_admission(db_session, fixture.run, fixture.receipt, fixture.work, admission_guard=require_current_security_admission)
    assert rejected.value.status_code == 409
    assert rejected.value.detail["code"] == "security_admission_authority_changed"
    assert await admission_counts(db_session_factory) == [0, 0, 0]
