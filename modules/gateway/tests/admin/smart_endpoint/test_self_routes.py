"""Self-service Smart Endpoint preference and schema tests."""

import asyncio
import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from alembic.migration import MigrationContext
from alembic.operations import Operations
from src.admin.smart_endpoint import self_routes
from src.admin.smart_endpoint.self_routes import router
from src.app import UNIT_MODULES
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.models.organization import User
from src.shared.models.smart_endpoint import SmartEndpointOperation, SmartEndpointPreference
from src.shared.schemas.auth import TokenContext


@pytest.fixture
async def database(request, tmp_path):
    if getattr(request, "param", None) == "file":
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'preferences.db'}")
    else:
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: User.metadata.create_all(sync, tables=[User.__table__, SmartEndpointPreference.__table__, SmartEndpointOperation.__table__])
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add_all(
            [
                User(id="alice", org_id="org-a", team_id="team", email="alice@example.test", cognito_sub="alice-sub"),
                User(id="bob", org_id="org-a", team_id="team", email="bob@example.test", cognito_sub="bob-sub"),
                User(id="carol", org_id="org-b", team_id="team", email="carol@example.test", cognito_sub="carol-sub"),
            ]
        )
        await db.commit()
    yield factory
    await engine.dispose()


def app_for(factory, *, user_id="alice-sub", org_id="org-a"):
    app = FastAPI()
    app.include_router(router)

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: TokenContext(
        user_id=user_id,
        org_id=org_id,
        team_id="team",
        department_id="department",
        account_type="human",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return app


@pytest.mark.asyncio
async def test_put_only_changes_authenticated_user(database):
    assert "src.admin.smart_endpoint.self_routes" in UNIT_MODULES
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        response = await client.put("/me/smart-endpoint", json={"persona_key": "claude-code", "enabled": False})
        changed = await client.put("/me/smart-endpoint", json={"persona_key": "claude-code", "enabled": True})
        invalid = await client.put("/me/smart-endpoint", json={"persona_key": "codex", "enabled": False})
        target = await client.put("/me/smart-endpoint", json={"persona_key": "claude-code", "enabled": False, "principal_id": "bob"})
    assert response.status_code == changed.status_code == 200
    assert response.json() == {"persona_key": "claude-code", "enabled": False, "source": "preference", "revision": 1}
    assert changed.json()["enabled"] is True
    assert changed.json()["revision"] == 2
    assert invalid.status_code == target.status_code == 422
    async with database() as db:
        rows = (await db.scalars(select(SmartEndpointPreference))).all()
        assert len(rows) == 1
        assert (rows[0].org_id, rows[0].principal_kind, rows[0].principal_id, rows[0].updated_by) == ("org-a", "human", "alice", "alice")


@pytest.mark.asyncio
@pytest.mark.parametrize("database", ["file"], indirect=True)
@pytest.mark.parametrize("initial_revision", [0, 4])
@pytest.mark.parametrize("choices", [(True, True), (False, True)])
async def test_concurrent_puts_are_atomic(database, monkeypatch, initial_revision, choices):
    if initial_revision:
        async with database() as db:
            db.add(
                SmartEndpointPreference(
                    org_id="org-a",
                    principal_kind="human",
                    principal_id="alice",
                    persona_key="claude-code",
                    enabled=False,
                    revision=initial_revision,
                    updated_by="alice",
                )
            )
            await db.commit()

    callers_ready = asyncio.Barrier(2)
    reads_complete = asyncio.Barrier(2)
    resolve_caller = self_routes.caller
    get_preference = self_routes.get_preference
    sessions = []

    async def synchronized_caller(db, current_user):
        identity = await resolve_caller(db, current_user)
        sessions.append(db)
        await callers_ready.wait()
        return identity

    async def synchronized_read(db, **scope):
        preference = await get_preference(db, **scope)
        await reads_complete.wait()
        return preference

    with monkeypatch.context() as concurrent:
        concurrent.setattr(self_routes, "caller", synchronized_caller)
        concurrent.setattr(self_routes, "get_preference", synchronized_read)
        transport = ASGITransport(app=app_for(database), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.wait_for(
                asyncio.gather(*(client.put("/me/smart-endpoint", json={"persona_key": "claude-code", "enabled": enabled}) for enabled in choices)),
                timeout=10,
            )

    assert len(sessions) == 2 and sessions[0] is not sessions[1]
    assert [response.status_code for response in responses] == [200, 200]
    payloads = [response.json() for response in responses]
    assert [payload["enabled"] for payload in payloads] == list(choices)
    assert sorted(payload["revision"] for payload in payloads) == [initial_revision + 1, initial_revision + 2]
    latest = max(payloads, key=lambda payload: payload["revision"])
    async with database() as db:
        rows = (await db.scalars(select(SmartEndpointPreference))).all()
        assert len(rows) == 1
        preference = rows[0]
        assert (preference.org_id, preference.principal_kind, preference.principal_id, preference.persona_key) == (
            "org-a",
            "human",
            "alice",
            "claude-code",
        )
        assert (preference.enabled, preference.revision, preference.updated_by) == (latest["enabled"], initial_revision + 2, "alice")
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        resolved = await client.get("/me/smart-endpoint")
    assert resolved.status_code == 200
    assert resolved.json() == latest


@pytest.mark.asyncio
async def test_get_without_preference_returns_observed_state(database):
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        disabled = await client.get("/me/smart-endpoint")
    assert disabled.status_code == 200
    assert disabled.json() == {"persona_key": "claude-code", "enabled": False, "source": "platform_observed", "revision": None}

    async with database() as db:
        db.add(
            SmartEndpointOperation(
                id="enabled-operation",
                action="enable",
                status="succeeded",
                idempotency_key="enabled",
                request_digest="digest",
                actor_user_id="alice",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        enabled = await client.get("/me/smart-endpoint")
    assert enabled.status_code == 200
    assert enabled.json() == {"persona_key": "claude-code", "enabled": True, "source": "platform_observed", "revision": None}


@pytest.mark.asyncio
async def test_explicit_preference_overrides_observed_state(database):
    async with database() as db:
        db.add(
            SmartEndpointOperation(
                id="enabled-operation",
                action="enable",
                status="succeeded",
                idempotency_key="enabled",
                request_digest="digest",
                actor_user_id="alice",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        saved = await client.put("/me/smart-endpoint", json={"persona_key": "claude-code", "enabled": False})
        resolved = await client.get("/me/smart-endpoint")
    assert saved.status_code == resolved.status_code == 200
    assert resolved.json() == {"persona_key": "claude-code", "enabled": False, "source": "preference", "revision": 1}


@pytest.mark.asyncio
async def test_opposite_preferences_resolve_independently_across_orgs(database):
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as alice:
        alice_saved = await alice.put("/me/smart-endpoint", json={"persona_key": "claude-code", "enabled": False})
    async with AsyncClient(transport=ASGITransport(app=app_for(database, user_id="carol-sub", org_id="org-b")), base_url="http://test") as carol:
        carol_saved = await carol.put("/me/smart-endpoint", json={"persona_key": "claude-code", "enabled": True})
        carol_status = await carol.get("/me/smart-endpoint")
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as alice:
        alice_status = await alice.get("/me/smart-endpoint")

    assert alice_saved.status_code == carol_saved.status_code == alice_status.status_code == carol_status.status_code == 200
    assert alice_status.json() == {"persona_key": "claude-code", "enabled": False, "source": "preference", "revision": 1}
    assert carol_status.json() == {"persona_key": "claude-code", "enabled": True, "source": "preference", "revision": 1}
    async with database() as db:
        rows = (await db.scalars(select(SmartEndpointPreference))).all()
        assert {(row.org_id, row.principal_id, row.enabled) for row in rows} == {
            ("org-a", "alice", False),
            ("org-b", "carol", True),
        }


@pytest.mark.asyncio
async def test_foreign_tenant_row_cannot_resolve_or_be_overwritten(database):
    async with database() as db:
        db.add(
            SmartEndpointPreference(
                org_id="org-b",
                principal_kind="human",
                principal_id="alice",
                persona_key="claude-code",
                enabled=True,
                updated_by="carol",
            )
        )
        await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as alice:
        before = await alice.get("/me/smart-endpoint")
        targeted = await alice.get("/me/smart-endpoint/org-b")
        saved = await alice.put("/me/smart-endpoint", json={"persona_key": "claude-code", "enabled": False})
    assert before.status_code == 200
    assert before.json() == {"persona_key": "claude-code", "enabled": False, "source": "platform_observed", "revision": None}
    assert targeted.status_code == 404
    assert saved.status_code == 200
    async with database() as db:
        rows = (await db.scalars(select(SmartEndpointPreference).order_by(SmartEndpointPreference.org_id))).all()
        assert [(row.org_id, row.principal_id, row.enabled, row.updated_by) for row in rows] == [
            ("org-a", "alice", False, "alice"),
            ("org-b", "alice", True, "carol"),
        ]


@pytest.mark.parametrize("source", ["model", "migration"])
def test_preference_schema_enforces_one_row_per_scope(source):
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as connection:
            if source == "model":
                SmartEndpointPreference.metadata.create_all(connection, tables=[SmartEndpointPreference.__table__])
            else:
                path = Path(__file__).parents[3] / "alembic/versions/185_smart_endpoint_preference.py"
                spec = importlib.util.spec_from_file_location("smart_endpoint_preference_migration", path)
                migration = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration)
                with patch.object(migration, "op", Operations(MigrationContext.configure(connection))):
                    migration.upgrade()
        columns = {column["name"] for column in inspect(engine).get_columns("smart_endpoint_preferences")}
        assert {"org_id", "principal_kind", "principal_id", "persona_key", "enabled", "revision", "updated_by", "updated_at"} <= columns
        with Session(engine) as session:
            session.add_all(
                [
                    SmartEndpointPreference(
                        org_id="a", principal_kind="human", principal_id="u", persona_key="claude-code", enabled=False, updated_by="u"
                    ),
                    SmartEndpointPreference(
                        org_id="b", principal_kind="human", principal_id="u", persona_key="claude-code", enabled=True, updated_by="u"
                    ),
                ]
            )
            session.commit()
            assert session.query(SmartEndpointPreference).count() == 2
            session.add(
                SmartEndpointPreference(org_id="a", principal_kind="human", principal_id="u", persona_key="claude-code", enabled=True, updated_by="u")
            )
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()
