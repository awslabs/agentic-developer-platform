"""Real PostgreSQL proves the final fence shares the revocation transaction lock."""

import asyncio
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from l5_services.admission import persist_admission
from l5_services.models.configuration import Configuration
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from src.auth.l5_security_admission import require_current_security_admission
from src.products.models import Product, ProductSourceBinding
from src.shared.models.base import Base
from src.shared.models.vault import CredentialServiceDelegation
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from tests.products.test_l5_security_admission_fence import admission_counts
from tests.products.test_l5_security_admission_fence import consent_fixture as consent_fixture
from tests.products.test_l5_security_admission_fence import l5_owner as l5_owner
from tests.products.test_l5_security_admission_fence import prepared_security as prepared_security


@pytest.fixture
async def test_engine(pg_url):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    tables = {
        table
        for table in Base.metadata.tables.values()
        if table.name.startswith("product_")
        or table.name
        in {
            "products",
            "projects",
            "organizations",
            "users",
            "tenant_memberships",
            "team_memberships",
            "credential_service_delegations",
            "channel_tenant_map",
            "user_credentials",
            "security_audit_logs",
        }
    }
    while True:
        required = {foreign_key.column.table for table in tables for foreign_key in table.foreign_keys}
        if required <= tables:
            break
        tables |= required
    try:
        async with engine.begin() as connection:
            await connection.run_sync(lambda conn: Base.metadata.create_all(conn, tables=list(tables)))
        yield engine
    finally:
        await engine.dispose()


async def test_fence_locks_authority_until_atomic_commit(db_session, db_session_factory, prepared_security):  # noqa: F811
    fixture = prepared_security
    fenced, release = asyncio.Event(), asyncio.Event()

    async def held_guard(db, run):
        await require_current_security_admission(db, run)
        fenced.set()
        await asyncio.wait_for(release.wait(), 10)

    pending = asyncio.create_task(
        persist_admission(
            db_session,
            fixture.run,
            fixture.receipt,
            fixture.work,
            admission_guard=held_guard,
        )
    )
    try:
        await asyncio.wait_for(fenced.wait(), 10)
        # Independent connections prove actual row locks, including the shared
        # Configuration mutex used by owner-grant revocation.
        for model, predicate in (
            (Product, Product.id == fixture.run.product_id),
            (Configuration, Configuration.configuration_id == fixture.run.configuration_id),
            (ProductSourceBinding, ProductSourceBinding.id == fixture.source_binding.id),
            (CredentialServiceDelegation, CredentialServiceDelegation.id == fixture.parent.id),
        ):
            async with db_session_factory() as observer:
                with pytest.raises(DBAPIError) as locked:
                    await observer.scalar(select(model).where(predicate).with_for_update(nowait=True))
                assert locked.value.orig.sqlstate == "55P03"
        assert await admission_counts(db_session_factory) == [0, 0, 0]
    finally:
        release.set()
        await asyncio.wait_for(pending, 10)
    assert await admission_counts(db_session_factory) == [1, 1, 1]


async def test_revocation_wins_while_prepared_admission_waits(db_session, db_session_factory, prepared_security, monkeypatch):  # noqa: F811
    fixture = prepared_security
    product_locked = asyncio.Event()
    original_get = db_session.get

    async def observed_get(model, *args, **kwargs):
        value = await original_get(model, *args, **kwargs)
        if model is Product and kwargs.get("with_for_update"):
            product_locked.set()
        return value

    monkeypatch.setattr(db_session, "get", observed_get)
    pending = None
    try:
        async with db_session_factory() as revoker:
            await revoker.get(Configuration, (fixture.run.tenant_id, fixture.run.configuration_id), with_for_update=True)
            parent = await revoker.get(CredentialServiceDelegation, fixture.parent.id, with_for_update=True)
            parent.revoked_at = datetime.now(UTC)
            parent.revision += 1
            await revoker.flush()
            pending = asyncio.create_task(
                persist_admission(
                    db_session,
                    fixture.run,
                    fixture.receipt,
                    fixture.work,
                    admission_guard=require_current_security_admission,
                )
            )
            await asyncio.wait_for(product_locked.wait(), 10)
            # Admission now holds Product and must wait for revocation's Config
            # lock. Its cached prepared parent is still unrevoked.
            assert fixture.parent.revoked_at is None
            assert not pending.done()
            await revoker.commit()
        with pytest.raises(HTTPException) as rejected:
            await asyncio.wait_for(pending, 10)
        assert rejected.value.detail["code"] == "security_admission_authority_changed"
        assert await admission_counts(db_session_factory) == [0, 0, 0]
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
