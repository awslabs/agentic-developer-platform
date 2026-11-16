"""A real PostgreSQL root lock fences stale authority journal writers."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.attempt import WorkerAttempt
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.preparation import AdmissionPreparation
from l5_services.models.receipt import RunReceipt
from l5_services.models.run import Run
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.models.work import Work
from sqlalchemy import ForeignKeyConstraint, MetaData, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_security_rescan_authorization as renewal
from src.l5_integration import GatewayConfigurationBackend
from src.l5_security_remediation_rescan import Journal
from src.products.models import Product, ProductOperation, ProductProjectBinding, ProductSourceBinding, Project
from src.shared.models.audit import AuditLog
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, TeamMembership, User
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation, UserCredential
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from tests.products.test_continuum_verification_postgres import blocked_by
from tests.products.test_l5_rescan_authorization import (
    accept,
    consent_fixture,  # noqa: F401
    l5_owner,  # noqa: F401
    pending,  # noqa: F401
    prepared_security,  # noqa: F401
    verification,  # noqa: F401
)


@pytest.mark.integration
async def test_stale_authority_writer_waits_for_renewal_then_refuses(pg_url, pending):  # noqa: F811
    ex = pending
    before = {column.name: deepcopy(getattr(ex.row, column.name)) for column in SecurityRemediation.__table__.columns}
    await accept(ex)
    accepted = deepcopy(ex.row.receipt)
    engine = create_async_engine(to_async_url(pg_url))
    async with engine.begin() as connection:
        for model in (SecurityRemediation, SecurityRemediationAttempt):
            table = model.__table__.to_metadata(MetaData())
            for constraint in list(table.constraints):
                if isinstance(constraint, ForeignKeyConstraint):
                    table.constraints.remove(constraint)
            await connection.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as seed:
        seed.add(SecurityRemediation(**before))
        await seed.commit()
    identity = (ex.row.tenant_id, ex.row.result_id, ex.row.artifact_id)
    try:
        async with sessions() as writer, sessions() as stale, sessions() as observer:
            backend = SimpleNamespace(db=stale, actor=ex.backend.actor)
            journal = Journal(backend, ex.row.result_id, ex.row.artifact_id)
            old = await journal.read()
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            stale_pid = await stale.scalar(text("SELECT pg_backend_pid()"))
            row = await writer.get(SecurityRemediation, identity, with_for_update=True)
            row.receipt = accepted
            task = asyncio.create_task(journal.once("readiness_delegation", old["readiness_delegation"]))
            try:
                await blocked_by(observer, stale_pid, writer_pid)
                await writer.commit()
                with pytest.raises(HTTPException) as error:
                    await task
                assert error.value.detail["code"] == "remediation_authorization_changed"
                saved = await observer.get(SecurityRemediation, identity, populate_existing=True)
                assert saved.receipt == accepted
                assert saved.receipt["rescan_workflow"]["authorization_renewals"][0]["workflow"] == {}
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
    finally:
        await engine.dispose()


@pytest.mark.integration
async def test_concurrent_owner_acceptance_serializes_and_replays_one_epoch(pg_url, pending, db_session, monkeypatch):  # noqa: F811
    ex = pending
    preview = await renewal.preview(*ex.arguments)
    body = {"scope_digest": preview["scope_digest"], "expires_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat()}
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
        BindingOperation,
        SetupIntent,
        SetupWork,
        AuditLog,
        AdmissionPreparation,
    )
    async with engine.begin() as connection:
        for model in models:
            table = model.__table__.to_metadata(MetaData())
            for constraint in list(table.constraints):
                if isinstance(constraint, ForeignKeyConstraint):
                    table.constraints.remove(constraint)
            await connection.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as seed:
        for model in models:
            for row in (await db_session.scalars(select(model))).all():
                seed.add(model(**{column.name: deepcopy(getattr(row, column.name)) for column in model.__table__.columns}))
        await seed.commit()

    def backend(db):
        result = GatewayConfigurationBackend(db, ex.backend.actor, publish=AsyncMock())

        async def current(*_):
            configuration = await db.get(Configuration, (ex.row.tenant_id, ex.configuration.configuration_id), populate_existing=True)
            version = await db.get(ConfigurationVersion, (ex.row.tenant_id, configuration.configuration_id, configuration.current_revision))
            return configuration, version

        async def binding(*_):
            return await db.get(Binding, (ex.row.tenant_id, ex.base.binding.binding_id), populate_existing=True)

        async def run(*_):
            return await db.get(Run, (ex.row.tenant_id, ex.base.run.run_id), populate_existing=True)

        result.current, result.get_binding, result.get_run = current, binding, run
        return result

    locked, release = asyncio.Event(), asyncio.Event()
    ordinary = renewal.scope

    async def pause_first(value, *args, **kwargs):
        if value is first_backend:
            locked.set()  # resolve() already holds the root FOR UPDATE lock.
            await release.wait()
        return await ordinary(value, *args, **kwargs)

    monkeypatch.setattr(renewal, "scope", pause_first)
    try:
        async with sessions() as first, sessions() as second, sessions() as observer:
            first_backend, second_backend = backend(first), backend(second)
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            counts = [
                await observer.scalar(select(func.count()).select_from(model))
                for model in (Run, RunReceipt, SetupIntent, CredentialServiceDelegation)
            ]

            async def submit(value):
                return await renewal.renew(value, *ex.arguments[1:], body, "concurrent_renewal_owner_0001", f'"{ex.version.hash}"')

            first_task = asyncio.create_task(submit(first_backend))
            second_task = None
            try:
                async with asyncio.timeout(5):
                    await locked.wait()
                second_task = asyncio.create_task(submit(second_backend))
                await blocked_by(observer, second_pid, first_pid)
                release.set()
                accepted, replay = await asyncio.gather(first_task, second_task)
                assert accepted == replay and accepted["sequence"] == 1
                row = await observer.get(SecurityRemediation, (ex.row.tenant_id, ex.row.result_id, ex.row.artifact_id), populate_existing=True)
                assert len(renewal.epochs(row.receipt["rescan_workflow"])) == 1
                assert row.receipt["rescan_workflow"]["authorization_renewals"][0]["workflow"] == {}
                assert [
                    await observer.scalar(select(func.count()).select_from(model))
                    for model in (Run, RunReceipt, SetupIntent, CredentialServiceDelegation)
                ] == counts
                grant = await observer.get(CredentialServiceDelegation, ex.grant.id)
                assert grant.revoked_at is None and grant.revision == 1
            finally:
                release.set()
                for task in (first_task, second_task):
                    if task is not None and not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
    finally:
        await engine.dispose()
