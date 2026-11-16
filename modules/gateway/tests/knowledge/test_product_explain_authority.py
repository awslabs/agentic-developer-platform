"""Explain release uses the current authority reader and transaction-held row locks."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import Boolean, DateTime, String, event, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from src import l5_consumer_authority
from src.knowledge.product_explain import _fence_service_authority
from src.shared.models.vault import CredentialServiceDelegation
from tests.migrations import conftest_postgres as postgres
from tests.products.test_l5_contribution_authority import contribution as contribution_fixture
from tests.products.test_l5_wa_reuse_authorization import consent
from tests.products.test_l5_wa_reuse_authorization import retained as retained_fixture
from tests.products.test_l5_wa_reuse_authorization import valid_token_context as reuse_token_fixture

contribution = contribution_fixture
retained = retained_fixture
valid_token_context = reuse_token_fixture
pg_server = postgres.pg_server
pg_url = postgres.pg_url


@pytest.fixture
async def readable_contribution(contribution):
    async with contribution.sessions() as database:
        await database.execute(update(CredentialServiceDelegation).values(operations=["credential:session", "source:read"]))
        await database.commit()
    return contribution


async def test_release_fence_reuses_current_authority(readable_contribution):
    selected = readable_contribution
    queries = []

    def record_select(state):
        if state.is_select:
            queries.append(str(state.statement.compile(dialect=postgresql.dialect())))

    async with selected.sessions() as database:
        event.listen(database.sync_session, "do_orm_execute", record_select)
        await _fence_service_authority(database, selected.actor, selected.run.product_id, [{"source_id": selected.publication.publication_id}])
    for table in ("credential_service_delegations", "l5_service_bindings", "l5_service_runs", "l5_service_publications"):
        matching = [query for query in queries if table in query]
        assert matching and all("FOR SHARE" in query for query in matching)


@pytest.mark.parametrize("revoked", ["grant", "parent"])
async def test_release_fence_denies_revoked_delegation(readable_contribution, revoked):
    selected = readable_contribution
    async with selected.sessions() as database:
        await _fence_service_authority(database, selected.actor, selected.run.product_id, [{"source_id": selected.publication.publication_id}])
    async with selected.sessions() as database:
        await database.execute(
            update(CredentialServiceDelegation)
            .where(
                CredentialServiceDelegation.id == getattr(selected, revoked).id,
            )
            .values(revoked_at=datetime.now(UTC))
        )
        await database.commit()
    async with selected.sessions() as database:
        with pytest.raises(HTTPException) as refusal:
            await _fence_service_authority(database, selected.actor, selected.run.product_id, [{"source_id": selected.publication.publication_id}])
        assert refusal.value.status_code == 404


@pytest.mark.parametrize("contribution", ["transform"], indirect=True)
async def test_release_fence_preserves_explicit_retained_result_consent(retained, test_client):
    granted, _, _ = await consent(test_client, retained)
    async with retained.sessions() as database:
        await _fence_service_authority(database, retained.actor, retained.run.product_id, [{"source_id": retained.publication.publication_id}])
    response = await test_client.delete(
        retained.path + "/reuse-authorizations/" + granted.json()["authorization_id"],
        headers={"If-Match": granted.headers["etag"]},
    )
    assert response.status_code == 200
    async with retained.sessions() as database:
        with pytest.raises(HTTPException) as refusal:
            await _fence_service_authority(database, retained.actor, retained.run.product_id, [{"source_id": retained.publication.publication_id}])
        assert refusal.value.status_code == 404


class FenceBase(DeclarativeBase):
    pass


class Authority(FenceBase):
    __tablename__ = "explain_authority_fixture"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


async def test_expiry_is_rechecked_after_last_authority_read(monkeypatch):
    from src.knowledge import product_explain

    class Clock(datetime):
        @classmethod
        def now(cls, timezone):
            return cls.instant

    Clock.instant = Clock(2030, 1, 1, tzinfo=UTC)
    expiration = Clock(2030, 1, 1, 0, 0, 1, tzinfo=UTC)
    monkeypatch.setattr(product_explain, "datetime", Clock)

    class Database:
        async def get(self, entity, identifier, **kwargs):
            assert kwargs == {"populate_existing": True, "with_for_update": {"read": True}}
            return SimpleNamespace(expires_at=expiration)

    async def current(database, actor, **kwargs):
        await database.get(Authority, kwargs["contribution_id"])
        if kwargs["contribution_id"] == "b":
            Clock.instant += timedelta(seconds=2)
        return SimpleNamespace(product_id="product"), object()

    monkeypatch.setattr(l5_consumer_authority, "current", current)
    with pytest.raises(HTTPException) as refusal:
        await _fence_service_authority(Database(), SimpleNamespace(org_id="tenant"), "product", [{"source_id": "a"}, {"source_id": "b"}])
    assert refusal.value.status_code == 404


@pytest.mark.parametrize("reader", ["get", "execute", "scalar", "scalars"])
async def test_release_fence_holds_all_read_locks_until_transaction_end(pg_url, monkeypatch, reader):
    engine = create_async_engine(postgres.to_async_url(pg_url))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(FenceBase.metadata.create_all)
        async with sessions() as database:
            database.add_all([Authority(id=identifier, expires_at=datetime.now(UTC) + timedelta(hours=1)) for identifier in ("a", "b")])
            await database.commit()
        last_reader = asyncio.Event()
        release_reader = asyncio.Event()

        async def current(database, actor, **kwargs):
            identifier = kwargs["contribution_id"]
            statement = select(Authority).where(Authority.id == identifier)
            if reader == "get":
                authority = await database.get(Authority, identifier)
            elif reader == "execute":
                authority = (await database.execute(statement)).scalar_one()
            elif reader == "scalar":
                authority = await database.scalar(statement)
            else:
                authority = (await database.scalars(statement)).one()
            if authority.revoked:
                raise HTTPException(404)
            if identifier == "b":
                last_reader.set()
                await release_reader.wait()
            return SimpleNamespace(product_id="product"), object()

        monkeypatch.setattr(l5_consumer_authority, "current", current)

        async def attempt_revocation():
            async with sessions() as writer:
                await writer.execute(text("SET LOCAL lock_timeout = '100ms'"))
                with pytest.raises(DBAPIError) as blocked:
                    await writer.execute(update(Authority).where(Authority.id == "a").values(revoked=True))
                assert blocked.value.orig.sqlstate == "55P03"

        async with sessions() as database:
            task = asyncio.create_task(
                _fence_service_authority(
                    database,
                    SimpleNamespace(org_id="tenant"),
                    "product",
                    [{"source_id": "a"}, {"source_id": "b"}],
                )
            )
            try:
                async with asyncio.timeout(10):
                    await last_reader.wait()
                    await attempt_revocation()
                    release_reader.set()
                    await task
                    await attempt_revocation()
            finally:
                release_reader.set()
                await task
            await database.rollback()
        async with sessions() as writer:
            await writer.execute(text("SET LOCAL lock_timeout = '100ms'"))
            await writer.execute(update(Authority).where(Authority.id == "a").values(revoked=True))
            await writer.commit()
    finally:
        await engine.dispose()
