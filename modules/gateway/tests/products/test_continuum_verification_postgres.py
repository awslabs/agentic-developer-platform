"""Real row locks keep a captured candidate from racing changed authority."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from l5_services.admission import persist_admission
from l5_services.models.attempt import WorkerAttempt
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.receipt import RunReceipt
from l5_services.models.run import Run
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from l5_services.models.work import Work
from sqlalchemy import ForeignKeyConstraint, MetaData, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.auth.l5_security_admission import require_current_security_admission
from src.l5_security_remediation_rescan import Journal
from src.products.models import Product, ProductOperation, ProductProjectBinding, ProductSourceBinding, Project
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, TeamMembership, User
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation, UserCredential
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from tests.products.test_continuum_verification_scope import (
    candidate_admission,
    consent_fixture,  # noqa: F401
    l5_owner,  # noqa: F401
    prepared_security,  # noqa: F401
    verification,  # noqa: F401
)


@pytest.fixture
async def captured_pg(pg_url, db_session, verification, test_client, l5_owner):  # noqa: F811
    parent, grant, run, receipt, work = await candidate_admission(db_session, test_client, verification, l5_owner)
    engine = create_async_engine(to_async_url(pg_url))
    models = (
        Product,
        ProductOperation,
        Project,
        ProductProjectBinding,
        ProductSourceBinding,
        Configuration,
        ConfigurationVersion,
        Binding,
        Run,
        WorkerAttempt,
        RunReceipt,
        Work,
        SecurityRemediation,
        SecurityRemediationAttempt,
        CredentialServiceDelegation,
        UserCredential,
        ChannelTenantMap,
        Organization,
        User,
        TeamMembership,
        TenantMembership,
    )
    # Copy complete real authority rows from mounted owner APIs. Only unrelated
    # FK parent tables are omitted; the exercised columns, JSONB and locks match.
    async with engine.begin() as connection:
        for model in models:
            table = model.__table__.to_metadata(MetaData())
            for constraint in list(table.constraints):
                if isinstance(constraint, ForeignKeyConstraint):
                    table.constraints.remove(constraint)
            await connection.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as target:
        for model in models:
            for row in (await db_session.scalars(select(model))).all():
                target.add(model(**{column.name: deepcopy(getattr(row, column.name)) for column in model.__table__.columns}))
        await target.commit()
    try:
        yield SimpleNamespace(sessions=sessions, parent=parent, grant=grant, run=run, receipt=receipt, work=work, ex=verification)
    finally:
        await engine.dispose()


async def blocked_by(observer, waiter, blocker):
    async with asyncio.timeout(5):
        while blocker not in await observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter}):
            await asyncio.sleep(0.01)


@pytest.mark.integration
@pytest.mark.parametrize("change", ["parent", "source", "configuration", "owner", "plan"])
async def test_captured_candidate_waits_then_rejects_changed_authority(captured_pg, change):
    h = captured_pg
    if change == "parent":
        model, key = CredentialServiceDelegation, h.parent.id
    elif change == "source":
        model, key = ProductSourceBinding, (h.run.tenant_id, h.ex.base.source_binding.id)
    elif change in {"configuration", "owner"}:
        model, key = Configuration, (h.run.tenant_id, h.run.configuration_id)
    else:
        model, key = SecurityRemediation, (h.run.tenant_id, h.ex.ref["result_id"], h.ex.ref["artifact_id"])
    async with h.sessions() as writer, h.sessions() as admission, h.sessions() as observer:
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        admission_pid = await admission.scalar(text("SELECT pg_backend_pid()"))
        row = await writer.get(model, key, with_for_update=True)
        pending = asyncio.create_task(persist_admission(admission, h.run, h.receipt, h.work, admission_guard=require_current_security_admission))
        try:
            await blocked_by(observer, admission_pid, writer_pid)
            if change == "parent":
                row.revoked_at = datetime.now(UTC)
            elif change == "source":
                row.generation += 1
            elif change == "configuration":
                row.current_revision += 1
            elif change == "owner":
                row.owner_id = "changed-owner"
            else:
                value = deepcopy(row.receipt)
                value["rescan_plan"]["max_scans"] = 2
                row.receipt = value
            await writer.commit()
            with pytest.raises(HTTPException) as error:
                await pending
            assert error.value.detail["code"] == "security_admission_authority_changed"
            assert [await observer.scalar(select(func.count()).select_from(model)) for model in (Run, RunReceipt, Work)] == [1, 0, 0]
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.integration
async def test_mode_selection_cannot_relabel_concurrent_legacy_effect(captured_pg):
    h = captured_pg
    key = (h.run.tenant_id, h.ex.ref["result_id"], h.ex.ref["artifact_id"])
    async with h.sessions() as writer, h.sessions() as selector, h.sessions() as observer:
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        selector_pid = await selector.scalar(text("SELECT pg_backend_pid()"))
        row = await writer.get(SecurityRemediation, key, with_for_update=True)
        legacy = {"schema_version": "1.0", "source": {"operation_id": "unknown-source-operation"}}
        row.receipt = {**row.receipt, "rescan_workflow": legacy}
        backend = SimpleNamespace(db=selector, actor=SimpleNamespace(org_id=h.run.tenant_id, user_id=h.ex.row.actor_id))
        journal = Journal(backend, key[1], key[2])
        pending = asyncio.create_task(journal.mode())
        try:
            await blocked_by(observer, selector_pid, writer_pid)
            await writer.commit()
            assert await pending is None
            assert await journal.read() == legacy
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.integration
@pytest.mark.parametrize("change", [None, "expired", "replaced-lease", "changed-intent"])
async def test_detached_admission_requires_live_fixed_continuation_authority(captured_pg, l5_owner, change):  # noqa: F811
    from src import l5_security_continuation as continuation
    from src.l5_continuation_context import ContinuationScope, aware, context, fence
    from src.l5_integration import GatewayConfigurationBackend

    h = captured_pg
    key = (h.run.tenant_id, h.ex.ref["result_id"], h.ex.ref["artifact_id"])
    async with h.sessions() as db:
        original = await db.get(Run, (h.run.tenant_id, h.ex.base.run.run_id))
        repair = await db.get(SecurityRemediation, key, with_for_update=True)
        retained = {**repair.receipt, "delivery_mode": "pull_request", "task_request": {"inputs": {"board": "frozen"}}}
        backend = GatewayConfigurationBackend(db, l5_owner)
        retained["continuation"] = await continuation.enqueue(backend, original, key[1], key[2], retained)
        repair.receipt = retained
        await db.commit()
        job = await db.get(ProductOperation, (h.run.tenant_id, retained["continuation"]["operation_id"]))
        job.state, job.lease_owner, job.lease_until = "running", "original-worker", datetime.now(UTC) + timedelta(seconds=90)
        if change == "expired":
            job.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        current = ContinuationScope(job.tenant_id, job.id, job.request_hash, aware(job.expires_at), lease_owner=job.lease_owner)
        if change == "replaced-lease":
            job.lease_owner = "replacement-worker"
        elif change == "changed-intent":
            repair.receipt = {**repair.receipt, "auto_rescan": False}
        await db.commit()

        async def guard(session, candidate):
            await fence(session)
            await require_current_security_admission(session, candidate)
            await fence(session, seal=True)

        with context(current):
            if change is None:
                await persist_admission(db, h.run, h.receipt, h.work, admission_guard=guard)
            else:
                with pytest.raises(HTTPException) as error:
                    await persist_admission(db, h.run, h.receipt, h.work, admission_guard=guard)
                assert error.value.detail["code"] in {
                    "remediation_continuation_expired",
                    "remediation_continuation_lease_changed",
                    "remediation_continuation_changed",
                }
        assert [await db.scalar(select(func.count()).select_from(model)) for model in (Run, RunReceipt, Work)] == (
            [2, 1, 1] if change is None else [1, 0, 0]
        )
