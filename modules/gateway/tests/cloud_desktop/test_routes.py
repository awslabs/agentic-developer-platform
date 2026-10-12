"""Mounted Dev Box API exercises real admission rows, not a mocked controller."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.auth.middleware import get_current_user_context
from src.cloud_desktop.routes import router
from src.shared.database import get_db
from src.shared.models.base import Base
from src.shared.models.dev_box import DevBox, DevBoxEvent, DevBoxOperation, DevBoxPolicy, DevBoxTemplate
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, User
from src.shared.models.vault import UserIdentity
from src.shared.schemas.auth import TokenContext


def context(subject, org="one"):
    return TokenContext(
        user_id=subject, org_id=org, team_id="team", department_id="dept", account_type="human", expires_at=datetime.now(UTC) + timedelta(hours=1)
    )


@pytest.fixture
async def database(monkeypatch):
    monkeypatch.setenv("BG_DEV_BOX_DEPLOYMENT_ID", "test-deployment")
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine.sync_engine, "connect")
    def enable_fks(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    tables = [
        Organization.__table__,
        User.__table__,
        TenantMembership.__table__,
        UserIdentity.__table__,
        DevBoxPolicy.__table__,
        DevBoxTemplate.__table__,
        DevBox.__table__,
        DevBoxOperation.__table__,
        DevBoxEvent.__table__,
    ]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([Organization(id="one", name="One"), Organization(id="two", name="Two")])
        session.add_all(
            [
                User(id="alice", org_id="one", team_id="team", email="alice@example.test", cognito_sub="alice-sub"),
                User(id="bob", org_id="one", team_id="team", email="bob@example.test", cognito_sub="bob-sub"),
                User(id="other", org_id="two", team_id="team", email="other@example.test", cognito_sub="other-sub"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                TenantMembership(user_id=identity, tenant_id=org, revoked_at=None)
                for identity, org in (("alice", "one"), ("bob", "one"), ("other", "two"))
            ]
        )
        session.add_all(
            [
                DevBoxPolicy(
                    id="p1",
                    org_id="one",
                    deployment_id="test-deployment",
                    enabled=True,
                    max_live_boxes=1,
                    max_running_boxes=1,
                    allowed_sizes=["small"],
                    max_disk_gb=50,
                ),
                DevBoxPolicy(
                    id="p2",
                    org_id="two",
                    deployment_id="test-deployment",
                    enabled=True,
                    max_live_boxes=1,
                    max_running_boxes=1,
                    allowed_sizes=["small"],
                    max_disk_gb=50,
                ),
                DevBoxTemplate(id="t1", name="assistant", revision="r1", profile="crew", instance_size="small", disk_gb=30, approved=True),
            ]
        )
        await session.commit()
    yield factory
    await engine.dispose()


def client(factory, caller, *, raise_server_exceptions=False):
    app = FastAPI()
    app.include_router(router)

    async def get_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[get_current_user_context] = lambda: caller
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def create(http, key="setup-1", profile="crew"):
    return http.post("/cloud-desktops", headers={"Idempotency-Key": key}, json={"template": "assistant", "profile": profile})


@pytest.mark.asyncio
async def test_duplicate_request_and_changed_digest_have_one_reservation(database):
    http = client(database, context("alice-sub"))
    first = create(http)
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "pending"
    assert create(http).json() == first.json()
    assert create(http, profile="different").status_code == 409
    assert create(http, key="second").status_code == 409
    async with database() as db:
        assert await db.scalar(select(func.count(DevBox.id))) == 1
        assert await db.scalar(select(func.count(DevBoxOperation.id))) == 1
        assert await db.scalar(select(func.count(DevBoxEvent.id))) == 1


@pytest.mark.asyncio
async def test_owner_scope_revocation_and_quota(database, monkeypatch):
    alice = client(database, context("alice-sub"))
    bob = client(database, context("bob-sub"))
    other = client(database, context("other-sub", "two"))
    forged_org = client(database, context("other-sub", "one"), raise_server_exceptions=True)
    admitted = create(alice).json()
    identifier = admitted["desktop_id"]
    assert create(bob).status_code == 403
    assert bob.get(f"/cloud-desktops/{identifier}").status_code == 404
    assert bob.get(f"/cloud-desktops/{identifier}/operations/{admitted['operation_id']}").status_code == 404
    assert bob.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "x"}).status_code == 404
    assert other.get(f"/cloud-desktops/{identifier}").status_code == 404
    assert other.get("/cloud-desktops").json()["items"] == []
    assert create(forged_org, key="forged-org").status_code == 403
    assert create(other).status_code == 202
    assert alice.get(f"/cloud-desktops/{identifier}").json()["observed_state"] == "unknown"
    assert len(alice.get("/cloud-desktops").json()["items"]) == 1
    async with database() as db:
        member = await db.scalar(select(TenantMembership).where(TenantMembership.user_id == "alice"))
        member.revoked_at = datetime.now(UTC)
        await db.commit()
    assert alice.get("/cloud-desktops").status_code == 403
    assert alice.get(f"/cloud-desktops/{identifier}").status_code == 403
    assert create(alice, key="new").status_code == 403
    monkeypatch.setenv("BG_DEV_BOX_DEPLOYMENT_ID", "other-deployment")
    assert alice.get(f"/cloud-desktops/{identifier}").status_code == 403


@pytest.mark.asyncio
async def test_policy_and_template_default_deny_without_reservation(database, monkeypatch):
    http = client(database, context("alice-sub"))
    assert create(http, profile="unapproved").status_code == 403
    assert (
        http.post(
            "/cloud-desktops", json={"template": "assistant", "profile": "crew", "user_id": "bob"}, headers={"Idempotency-Key": "forged"}
        ).status_code
        == 422
    )
    async with database() as db:
        policy = await db.get(DevBoxPolicy, "p1")
        policy.enabled = False
        await db.commit()
    assert create(http).status_code == 403
    async with database() as db:
        policy = await db.get(DevBoxPolicy, "p1")
        policy.enabled = True
        policy.max_running_boxes = 0
        await db.commit()
    assert create(http).status_code == 403
    monkeypatch.delenv("BG_DEV_BOX_DEPLOYMENT_ID")
    assert create(http).status_code == 403
    async with database() as db:
        assert await db.scalar(select(func.count(DevBox.id))) == 0


@pytest.mark.asyncio
async def test_conflicts_and_unknown_operation_are_pollable(database):
    http = client(database, context("alice-sub"))
    setup = create(http).json()
    identifier = setup["desktop_id"]
    url = f"/cloud-desktops/{identifier}/operations/{setup['operation_id']}"
    assert http.get(url).json()["status"] == "pending"
    assert http.get(f"/cloud-desktops/{identifier}/operations/not-an-operation").status_code == 404
    assert http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-1"}).status_code == 409
    async with database() as db:
        operation = await db.get(DevBoxOperation, setup["operation_id"])
        operation.status = "unknown"
        await db.commit()
    assert http.get(url).json()["status"] == "unknown"
    assert http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "release-1"}).status_code == 409
    async with database() as db:
        operation = await db.get(DevBoxOperation, setup["operation_id"])
        operation.status = "succeeded"
        await db.commit()
    stop = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-1"})
    assert stop.status_code == 202 and stop.json()["status"] == "pending"
    assert http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-1"}).json() == stop.json()
    assert http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "stop-1"}).status_code == 409
    async with database() as db:
        operation = await db.get(DevBoxOperation, stop.json()["operation_id"])
        operation.status = "succeeded"
        await db.commit()
    release = http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "release-1"})
    assert release.status_code == 202 and release.json()["status"] == "pending"
    assert create(http, key="new-setup").status_code == 409
    assert http.get(f"/cloud-desktops/{identifier}").json()["desired_state"] == "released"
    assert http.get(f"/cloud-desktops/{identifier}").json()["observed_state"] == "unknown"


@pytest.mark.asyncio
async def test_disabled_admission_still_allows_owner_cleanup(database):
    http = client(database, context("alice-sub"))
    setup = create(http).json()
    identifier = setup["desktop_id"]
    async with database() as db:
        operation = await db.get(DevBoxOperation, setup["operation_id"])
        operation.status = "succeeded"
        policy = await db.get(DevBoxPolicy, "p1")
        policy.enabled = False
        await db.commit()
    assert create(http, key="new").status_code == 403
    assert http.post(f"/cloud-desktops/{identifier}/start", headers={"Idempotency-Key": "start"}).status_code == 403
    stop = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop"})
    assert stop.status_code == 202
    async with database() as db:
        operation = await db.get(DevBoxOperation, stop.json()["operation_id"])
        operation.status = "succeeded"
        await db.commit()
    release = http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "release"})
    assert release.status_code == 202 and release.json()["status"] == "pending"
    assert http.get(f"/cloud-desktops/{identifier}").json()["observed_state"] == "unknown"
