"""Registration races and rollback against a disposable PostgreSQL server."""

import asyncio
import importlib.util
import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models.cloud_account import CloudAccount
from app.models.cluster import Cluster
from app.models.cluster_registration_request import ClusterRegistrationRequest
from app.models.event import Event
from app.models.organization import Organization
from app.models.organization_grant import OrganizationGrantRecord
from app.models.workspace import Workspace
from app.models.workspace_grant import WorkspaceGrantRecord
from app.models.workspace_grant_change import WorkspaceGrantChange
from app.services.existing_cluster_registration import commit_existing_cluster
from tests.test_existing_cluster_registration_writer import CONNECTION, TARGET, request
from tests.test_installation_postgres import (
    installation_postgres_url as installation_postgres_url,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("SUPERPLANE_TEST_POSTGRES_URL")
    and importlib.util.find_spec("pgserver") is None,
    reason="requires pgserver (installed by domain CI) or a disposable PostgreSQL URL",
)


@pytest.fixture
async def registration_db(installation_postgres_url):
    schema = "registration_test_" + uuid.uuid4().hex
    admin = create_async_engine(installation_postgres_url)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        installation_postgres_url,
        connect_args={"server_settings": {"search_path": schema}},
    )
    tables = {
        model.__table__
        for model in (
            Organization,
            OrganizationGrantRecord,
            CloudAccount,
            Cluster,
            Workspace,
            WorkspaceGrantRecord,
            WorkspaceGrantChange,
            Event,
            ClusterRegistrationRequest,
        )
    }
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(sync, tables=list(tables))
            )
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def seeded_caller(sessions):
    org_id = uuid.uuid4()
    caller = SimpleNamespace(
        source_org_id="fictional-org",
        principal=SimpleNamespace(subject="fictional-admin", account_type="human"),
    )
    async with sessions() as db:
        db.add(
            Organization(id=org_id, name="fictional-org", adp_org_id="fictional-org")
        )
        db.add(
            OrganizationGrantRecord(
                org_id=org_id,
                principal=caller.principal.subject,
                principal_type="human",
                permissions="organization:administer",
                granted_by=caller.principal.subject,
            )
        )
        await db.commit()
    return org_id, caller


async def counts(sessions):
    async with sessions() as db:
        return {
            model.__tablename__: await db.scalar(
                select(text("count(*)")).select_from(model.__table__)
            )
            for model in (
                CloudAccount,
                Cluster,
                Workspace,
                WorkspaceGrantRecord,
                WorkspaceGrantChange,
                Event,
                ClusterRegistrationRequest,
            )
        }


@pytest.mark.asyncio
async def test_concurrent_receipts_and_aliases_share_one_binding(registration_db):
    org_id, caller = await seeded_caller(registration_db)
    first = request()
    alias = first.model_copy(update={"operation_id": uuid.uuid4()})
    start = asyncio.Event()

    async def register(body):
        async with registration_db() as db:
            await start.wait()
            return await asyncio.wait_for(
                commit_existing_cluster(
                    db, org_id, caller, body, "base", CONNECTION, TARGET
                ),
                timeout=10,
            )

    requests = [asyncio.create_task(register(body)) for body in (first, first, alias)]
    start.set()
    results = await asyncio.gather(*requests)
    assert len({result["workspace_id"] for result in results}) == 1
    assert len({result["cluster_id"] for result in results}) == 1
    assert len({result["aws_account_id"] for result in results}) == 1
    assert sum(result["created"] for result in results) == 1
    assert await counts(registration_db) == {
        "cloud_accounts": 1,
        "clusters": 1,
        "workspaces": 1,
        "workspace_grants": 1,
        "workspace_grant_changes": 1,
        "events": 2,
        "cluster_registration_requests": 2,
    }
    async with registration_db() as db:
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db,
                org_id,
                caller,
                first.model_copy(update={"name": "changed"}),
                "base",
                CONNECTION,
                TARGET,
            )
        assert error.value.status_code == 409
    assert (await counts(registration_db))["cluster_registration_requests"] == 2


@pytest.mark.asyncio
async def test_failed_grant_audit_rolls_back_all_canonical_rows(
    registration_db, monkeypatch
):
    org_id, caller = await seeded_caller(registration_db)
    original_flush = AsyncSession.flush

    async def fail_grant_audit(self, *args, **kwargs):
        if any(isinstance(record, WorkspaceGrantChange) for record in self.new):
            raise SQLAlchemyError("offline audit failure")
        return await original_flush(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "flush", fail_grant_audit)
        async with registration_db() as db:
            with pytest.raises(HTTPException) as error:
                await commit_existing_cluster(
                    db, org_id, caller, request(), "base", CONNECTION, TARGET
                )
            assert error.value.status_code == 503
    assert all(value == 0 for value in (await counts(registration_db)).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_commit_failure_or_lost_ack_replays_one_canonical_binding(
    registration_db, monkeypatch, committed
):
    org_id, caller = await seeded_caller(registration_db)
    body = request()
    dialect = registration_db.kw["bind"].sync_engine.dialect
    original_commit = dialect.do_commit
    commits = []

    def interrupted_commit(connection):
        commits.append(committed)
        if committed:
            original_commit(connection)
        raise SQLAlchemyError("offline commit acknowledgement unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(dialect, "do_commit", interrupted_commit)
        async with registration_db() as db:
            with pytest.raises(HTTPException) as error:
                await commit_existing_cluster(
                    db, org_id, caller, body, "base", CONNECTION, TARGET
                )
            assert error.value.status_code == 503
            assert "acknowledgement" not in str(error.value.detail)
    assert commits == [committed]
    expected_counts = {
        "cloud_accounts": 1,
        "clusters": 1,
        "workspaces": 1,
        "workspace_grants": 1,
        "workspace_grant_changes": 1,
        "events": 2,
        "cluster_registration_requests": 1,
    }
    assert await counts(registration_db) == {
        name: count if committed else 0 for name, count in expected_counts.items()
    }
    async with registration_db() as db:
        durable_ids = {
            name: await db.scalar(select(model.id))
            for name, model in (
                ("workspace_id", Workspace),
                ("cluster_id", Cluster),
                ("aws_account_id", CloudAccount),
            )
        }
    async with registration_db() as db:
        retried = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
    assert retried["created"] is not committed
    if committed:
        assert all(
            str(retried[name]) == str(value) for name, value in durable_ids.items()
        )
    async with registration_db() as db:
        replayed = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
    assert replayed["created"] is False
    assert all(replayed[name] == retried[name] for name in durable_ids)
    assert await counts(registration_db) == expected_counts


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["namespace_uid", "cluster_created_at"])
async def test_postgres_replay_preserves_incarnation_and_revoked_grant(
    registration_db, changed
):
    org_id, caller = await seeded_caller(registration_db)
    body = request()
    async with registration_db() as db:
        initial = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
    before = await counts(registration_db)
    async with registration_db() as db:
        with pytest.raises(HTTPException) as conflict:
            await commit_existing_cluster(
                db,
                org_id,
                caller,
                body,
                "base",
                CONNECTION,
                {**TARGET, changed: "recreated-target"},
            )
        assert conflict.value.status_code == 409
    assert await counts(registration_db) == before
    revoked_at = datetime.now(UTC)
    async with registration_db() as db:
        grant = (await db.scalars(select(WorkspaceGrantRecord))).one()
        grant.revoked_at = revoked_at
        await db.commit()
    async with registration_db() as db:
        with pytest.raises(HTTPException) as denied:
            await commit_existing_cluster(
                db, org_id, caller, body, "base", CONNECTION, TARGET
            )
        assert denied.value.status_code == 403
    async with registration_db() as db:
        grant = (await db.scalars(select(WorkspaceGrantRecord))).one()
        assert grant.revoked_at == revoked_at
        workspace = (await db.scalars(select(Workspace))).one()
        assert str(workspace.id) == str(initial["workspace_id"])
    assert await counts(registration_db) == before
