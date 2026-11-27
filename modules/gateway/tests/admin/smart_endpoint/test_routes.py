"""Admission API tests against stored operation and event records."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.admin.smart_endpoint.routes import router
from src.admin.smart_endpoint.state import SmartEndpointState, current_state
from src.app import create_app
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.exceptions import BedrockGatewayError
from src.shared.models.base import Base
from src.shared.models.smart_endpoint import SmartEndpointEvent, SmartEndpointOperation
from src.shared.schemas.auth import TokenContext


@pytest.fixture
async def database():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.execute(text("CREATE TABLE users (id VARCHAR(255) PRIMARY KEY, cognito_sub VARCHAR(255))"))
        await connection.execute(text("INSERT INTO users (id, cognito_sub) VALUES ('admin', 'admin-sub')"))
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=[SmartEndpointOperation.__table__, SmartEndpointEvent.__table__])
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def app_for(factory, *, is_admin=True):
    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(BedrockGatewayError)
    async def gateway_error_handler(request: Request, exc: BedrockGatewayError):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.error, "message": exc.message})

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: TokenContext(
        user_id="admin-sub",
        org_id="",
        team_id="",
        department_id="",
        account_type="human",
        is_admin=is_admin,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["enable", "disable"])
async def test_admin_admits_pending_operation_and_event(database, action):
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        response = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "new-operation"}, json={"action": action})

    assert response.status_code == 202, response.text
    receipt = response.json()
    assert receipt["action"] == action
    assert receipt["status"] == "pending"
    assert receipt["progress"] == "admitted"
    assert receipt["actor_user_id"] == "admin"
    async with database() as db:
        operation = (await db.scalars(select(SmartEndpointOperation))).one()
        event = (await db.scalars(select(SmartEndpointEvent))).one()
        assert receipt["id"] == operation.id
        assert event.operation_id == operation.id
        assert event.event_type == f"{action}_admitted"


def test_production_app_registers_smart_endpoint_operations():
    with patch("src.l5_backend_registry.install_l5_backends"):
        app = create_app()
    # Verify registration through the complete production factory, then generate
    # schemas for the registered Smart Endpoint routes. Traversing every other
    # product's OpenAPI models is unrelated to this registration contract.
    paths = {"/openapi.json", "/admin/smart-endpoint", "/admin/smart-endpoint/operations"}
    app.router.routes = [route for route in app.routes if getattr(route, "path", None) in paths]
    response = TestClient(app).get("/openapi.json")
    assert response.status_code == 200, response.text
    assert "post" in response.json()["paths"]["/admin/smart-endpoint/operations"]
    assert "get" in response.json()["paths"]["/admin/smart-endpoint"]


@pytest.mark.asyncio
async def test_admin_can_read_status_after_toggle(database):
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        admitted = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "admin-toggle"}, json={"action": "enable"})
        status = await client.get("/admin/smart-endpoint")
    assert admitted.status_code == 202
    assert status.status_code == 200, status.text
    assert status.json()["desired"] == "enabled"
    assert status.json()["active_operation_id"] == admitted.json()["id"]


@pytest.mark.asyncio
async def test_non_admin_cannot_toggle_or_read_status(database):
    async with AsyncClient(transport=ASGITransport(app=app_for(database, is_admin=False)), base_url="http://test") as client:
        refused = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "refused"}, json={"action": "enable"})
        status = await client.get("/admin/smart-endpoint")
    assert refused.status_code == 403, refused.text
    assert status.status_code == 403, status.text
    async with database() as db:
        assert (await db.scalars(select(SmartEndpointOperation))).all() == []
        assert (await db.scalars(select(SmartEndpointEvent))).all() == []


@pytest.mark.asyncio
async def test_same_key_replays_operation_but_different_body_conflicts(database):
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        first = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "replay-key"}, json={"action": "enable"})
        second = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "replay-key"}, json={"action": "enable"})
        changed = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "replay-key"}, json={"action": "disable"})
    assert first.status_code == second.status_code == 202
    assert second.json() == first.json()
    assert changed.status_code == 409
    async with database() as db:
        assert len((await db.scalars(select(SmartEndpointOperation))).all()) == 1
        assert len((await db.scalars(select(SmartEndpointEvent))).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("active_status", ["pending", "unknown"])
async def test_second_key_conflicts_while_operation_in_flight(database, active_status):
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        first = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "first"}, json={"action": "enable"})
        assert first.status_code == 202
        async with database() as db:
            (await db.get(SmartEndpointOperation, first.json()["id"])).status = active_status
            await db.commit()
        second = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "second"}, json={"action": "disable"})
        replayed = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "first"}, json={"action": "enable"})
    assert second.status_code == 409
    assert replayed.status_code == 202
    assert replayed.json()["id"] == first.json()["id"]
    async with database() as db:
        assert len((await db.scalars(select(SmartEndpointOperation))).all()) == 1
        assert len((await db.scalars(select(SmartEndpointEvent))).all()) == 1


@pytest.mark.asyncio
async def test_completed_toggle_allows_new_key_and_old_key_replays(database):
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        first = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "completed"}, json={"action": "enable"})
        assert first.status_code == 202
        async with database() as db:
            (await db.get(SmartEndpointOperation, first.json()["id"])).status = "succeeded"
            await db.commit()
        second = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "next"}, json={"action": "disable"})
        replayed = await client.post("/admin/smart-endpoint/operations", headers={"Idempotency-Key": "completed"}, json={"action": "enable"})
    assert second.status_code == replayed.status_code == 202
    assert second.json()["id"] != first.json()["id"]
    assert replayed.json()["id"] == first.json()["id"]
    async with database() as db:
        assert len((await db.scalars(select(SmartEndpointOperation))).all()) == 2
        assert len((await db.scalars(select(SmartEndpointEvent))).all()) == 2


@pytest.mark.asyncio
async def test_status_distinguishes_latest_request_from_last_success_and_limits_events(database):
    beginning = datetime(2026, 1, 1, tzinfo=UTC)
    async with database() as db:
        db.add_all(
            [
                SmartEndpointOperation(
                    id="previous",
                    action="disable",
                    status="succeeded",
                    idempotency_key="old",
                    request_digest="old",
                    actor_user_id="admin",
                    created_at=beginning,
                ),
                SmartEndpointOperation(
                    id="current",
                    action="enable",
                    status="pending",
                    idempotency_key="new",
                    request_digest="new",
                    actor_user_id="admin",
                    created_at=beginning + timedelta(hours=1),
                ),
            ]
        )
        await db.flush()
        db.add_all(
            SmartEndpointEvent(
                operation_id="current" if index else "previous",
                event_type=f"event-{index:02}",
                created_at=beginning + timedelta(minutes=index),
            )
            for index in range(25)
        )
        await db.commit()
        assert await current_state(db) == SmartEndpointState(desired="enabled", observed="disabled", active_operation_id="current")

    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        response = await client.get("/admin/smart-endpoint")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["desired"], body["observed"], body["active_operation_id"]) == ("enabled", "disabled", "current")
    assert [event["event_type"] for event in body["events"]] == [f"event-{index:02}" for index in range(24, 4, -1)]


@pytest.mark.asyncio
async def test_status_defaults_to_disabled_without_operations(database):
    async with database() as db:
        assert await current_state(db) == SmartEndpointState(desired="disabled", observed="disabled", active_operation_id=None)
    async with AsyncClient(transport=ASGITransport(app=app_for(database)), base_url="http://test") as client:
        response = await client.get("/admin/smart-endpoint")
    assert response.status_code == 200
    assert response.json() == {"desired": "disabled", "observed": "disabled", "active_operation_id": None, "events": []}
