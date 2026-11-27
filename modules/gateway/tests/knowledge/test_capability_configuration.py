"""SCN-01: revisioned Product Context settings and effective dependency reasons."""

import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import text

from src.auth.dependencies import get_current_user
from src.knowledge import capability_routes, routes
from src.knowledge.capability_configuration import Configuration, ConfigurationUpdate, describe, load, save
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.models.base import Base
from src.shared.models.vault import UserIdentity
from tests.knowledge.test_product_postgres import MIGRATIONS, A, B, actor, migrate, registry  # noqa: F401
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401


@pytest.fixture(autouse=True)
def deployed_engines(monkeypatch):
    monkeypatch.setenv("PRODUCT_CONTEXT_AVAILABLE_ENGINES", "search-v1,scip-v1,markdown-v1")
    monkeypatch.setenv("PRODUCT_CONTEXT_STORAGE_ROLE_ARN", "arn:aws:iam::123456789012:role/context-storage")
    monkeypatch.setenv("AGENT_CONTEXT_S3_BUCKET", "context-test-storage")
    monkeypatch.setenv("PRODUCT_CONTEXT_DEFAULT_KMS_KEY_ARN", "arn:aws:kms:us-east-1:123456789012:key/test-key")


@pytest.mark.parametrize("missing", ["PRODUCT_CONTEXT_STORAGE_ROLE_ARN", "AGENT_CONTEXT_S3_BUCKET", "PRODUCT_CONTEXT_DEFAULT_KMS_KEY_ARN"])
def test_documentation_requires_publication_storage(monkeypatch, missing):
    configuration = Configuration(capabilities={"documentation": True})
    assert describe(configuration, 1)["effective"]["capabilities"]["documentation"]
    monkeypatch.delenv(missing)
    view = describe(configuration, 1)
    assert view["requested"]["capabilities"]["documentation"]
    assert not view["effective"]["capabilities"]["documentation"]
    assert not view["availability"]["documentation"]
    assert view["reasons"]["documentation"] == "storage_unavailable"
    assert view["effective"]["capabilities"]["search"]


async def test_alembic_upgrade_records_configuration_revision(pg_url):  # noqa: F811
    from sqlalchemy.ext.asyncio import create_async_engine

    # This fixture isolates migration 020 without installing the schema before
    # its stamped parent. Later migrations require that real preceding schema.
    for arguments in (("stamp", "019_product_understanding"), ("upgrade", "020_product_context_config")):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", *arguments],
            cwd=MIGRATIONS.parent,
            env={**os.environ, "AC_DATABASE_URL": to_async_url(pg_url), "AC_RDS_IAM_AUTH": "false"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    engine = create_async_engine(to_async_url(pg_url))
    try:
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == "020_product_context_config"
            assert await connection.scalar(text("SELECT to_regclass('product_context_configurations') IS NOT NULL"))
    finally:
        await engine.dispose()


async def test_revision_history_and_effective_dependencies(registry):  # noqa: F811
    async with registry.engine.begin() as connection:
        await connection.run_sync(lambda conn: migrate(conn, "020_product_context_configuration.py"))
    async with registry.sessions() as session:
        revision, configuration = await load(session, "org-a", A)
        assert revision == 0
        assert describe(configuration, revision)["effective"]["capabilities"]["search"] is True
        requested = ConfigurationUpdate(
            expected_revision=0,
            sources=[
                {"kind": "binding", "id": "11111111-1111-1111-1111-111111111111"},
                {"kind": "asset", "id": "22222222-2222-2222-2222-222222222222"},
                {"kind": "asset", "id": "33333333-3333-3333-3333-333333333333"},
            ],
            capabilities={"search": True, "structure": False, "documentation": True, "impact": True},
        )
        revision, configuration = await save(session, "org-a", A, "owner", requested)
        assert revision == 1
        view = describe(configuration, revision, availability={"documentation": False})
        assert view["requested"]["capabilities"]["impact"] is True
        assert view["requested"]["capabilities"]["structure"] is False
        assert view["effective"]["capabilities"] == {
            "search": True,
            "structure": True,
            "documentation": False,
            "impact": True,
        }
        assert view["reasons"] == {"documentation": "engine_unavailable", "structure": "required_by_impact"}
        assert "progress" not in view and "indexed" not in view
        assert (await load(session, "org-a", B))[0] == 0
        assert (await load(session, "org-b", A))[0] == 0
        with pytest.raises(HTTPException) as conflict:
            await save(session, "org-a", A, "owner", requested)
        assert conflict.value.status_code == 409
        revised = requested.model_copy(
            update={
                "expected_revision": 1,
                "capabilities": configuration.capabilities.model_copy(update={"structure": True}),
            }
        )
        await save(session, "org-a", A, "owner", revised)
        rows = (
            await session.execute(
                text("""SELECT revision, configuration FROM product_context_configurations
            WHERE tenant_id='org-a' AND product_id=:product ORDER BY revision"""),
                {"product": A},
            )
        ).all()
        assert [row.revision for row in rows] == [1, 2]
        assert rows[0].configuration["capabilities"]["structure"] is False
        assert rows[1].configuration["capabilities"]["structure"] is True


def test_engine_and_bounds_are_validated():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Configuration(engines={"structure": "unregistered-v1"})
    with pytest.raises(ValidationError):
        Configuration(limits={"concurrency": 999})
    with pytest.raises(ValidationError):
        Configuration(schema_version=2)


async def test_agent_configuration_adapter_uses_shared_revision_service(monkeypatch):
    from src.internal import tools_context_configuration as adapter

    product = A
    actor = SimpleNamespace(org_id="org-a", is_admin=False)
    access = SimpleNamespace(product=SimpleNamespace(owner_user_id="owner", archived_at=None), member_id="owner")
    monkeypatch.setattr(adapter, "stored_product_actor", AsyncMock(return_value=actor))
    require_access = AsyncMock(return_value=access)
    monkeypatch.setattr(adapter, "require_product_access", require_access)
    current = Configuration()
    saver = AsyncMock(return_value=(1, current))
    loader = AsyncMock(return_value=(1, current))
    monkeypatch.setattr(adapter.configuration, "save", saver)
    monkeypatch.setattr(adapter.configuration, "load", loader)
    monkeypatch.setattr(adapter.configuration, "require_expected_revision", AsyncMock(return_value=current))

    async def context_sessions():
        yield object()

    monkeypatch.setattr(adapter, "get_agent_context_db", context_sessions)
    arguments = {"product_id": product, "configuration": {"schema_version": 1, "expected_revision": 0}}
    result = await adapter.execute("configuration_configure", arguments, {"user_id": "owner", "tenant_id": "org-a"}, object())
    assert json.loads(result["content"][0]["text"])["revision"] == 1
    assert saver.await_args.args[1:4] == ("org-a", product, "owner")
    await adapter.execute("configuration_show", {"product_id": product}, {"user_id": "owner", "tenant_id": "org-a"}, object())
    loader.assert_awaited_once()
    require_access.assert_awaited()


@pytest.fixture
async def configuration_api(registry, monkeypatch):  # noqa: F811
    await registry.upgrade()
    async with registry.engine.begin() as connection:
        await connection.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[UserIdentity.__table__]))
        await connection.run_sync(lambda conn: migrate(conn, "020_product_context_configuration.py"))
        for asset_id, kind in (("22222222-2222-2222-2222-222222222222", "doc"), ("33333333-3333-3333-3333-333333333333", "url")):
            await connection.execute(
                text("""INSERT INTO knowledge_assets (id, asset_type, source_ref, tenant_id, product_id, status)
                    VALUES (CAST(:id AS uuid), :kind, :ref, 'org-a', :product, 'registered')"""),
                {"id": asset_id, "kind": kind, "ref": f"https://example.test/{kind}", "product": B},
            )
    resolve = AsyncMock(return_value=SimpleNamespace(binding=SimpleNamespace(status="healthy")))
    monkeypatch.setattr(capability_routes, "resolve_source", resolve)
    app = FastAPI()
    app.include_router(routes._router)

    async def session():
        async with registry.sessions() as db:
            yield db

    registry.actor = actor("owner")
    app.dependency_overrides[get_agent_context_db] = session
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: registry.actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        yield client, registry, resolve


async def test_client_parity_and_effective_dependencies(configuration_api):
    client, fixture_registry, resolve = configuration_api
    path = f"/agent-context/products/{B}/configuration"
    initial = await client.get(path)
    assert initial.status_code == 200, initial.text
    assert initial.json()["revision"] == 0
    update = ConfigurationUpdate(
        expected_revision=0,
        sources=[
            {"kind": "binding", "id": "11111111-1111-1111-1111-111111111111"},
            {"kind": "asset", "id": "22222222-2222-2222-2222-222222222222"},
            {"kind": "asset", "id": "33333333-3333-3333-3333-333333333333"},
        ],
        capabilities={"search": True, "documentation": True, "structure": False, "impact": True},
    )
    response = await client.put(path, json=update.model_dump())
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["revision"] == 1 and saved["can_configure"] is True
    assert saved["requested"]["sources"] == update.model_dump()["sources"]
    assert saved["requested"]["capabilities"]["structure"] is False
    assert saved["effective"]["capabilities"]["structure"] is True
    assert saved["effective"]["capabilities"]["impact"] is True
    assert saved["reasons"]["structure"] == "required_by_impact"
    assert "indexing" not in saved and "progress" not in saved
    assert (await client.get(path)).json() == saved
    assert response.headers["cache-control"] == "no-store"
    assert resolve.await_count == 3
    assert resolve.await_args.args[1:] == (fixture_registry.actor.org_id, B, "11111111-1111-1111-1111-111111111111")


@pytest.mark.parametrize(
    ("engines", "available"),
    [
        (None, {"search": False, "structure": False, "documentation": False, "impact": False}),
        ("", {"search": False, "structure": False, "documentation": False, "impact": False}),
        ("unknown-v1,search-v10,scip-v10,markdown-v10", {"search": False, "structure": False, "documentation": False, "impact": False}),
        ("search-v1", {"search": True, "structure": False, "documentation": False, "impact": False}),
        ("search-v1,markdown-v1", {"search": True, "structure": False, "documentation": True, "impact": False}),
        ("search-v1,scip-v1", {"search": True, "structure": True, "documentation": False, "impact": True}),
        ("scip-v1,markdown-v1", {"search": False, "structure": True, "documentation": True, "impact": True}),
    ],
)
async def test_configuration_endpoints_and_agent_use_deployed_engines(configuration_api, monkeypatch, engines, available):
    from src.internal import tools_context_configuration as adapter

    client, fixture_registry, resolve = configuration_api
    if engines is None:
        monkeypatch.delenv("PRODUCT_CONTEXT_AVAILABLE_ENGINES")
    else:
        monkeypatch.setenv("PRODUCT_CONTEXT_AVAILABLE_ENGINES", engines)
    path = f"/agent-context/products/{B}/configuration"
    update = {"expected_revision": 0, "capabilities": {"search": True, "structure": False, "documentation": True, "impact": True}}
    response = await client.put(path, json=update)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["requested"]["capabilities"] == update["capabilities"]
    assert saved["availability"] == available
    assert saved["effective"]["capabilities"] == available
    if available["structure"]:
        assert saved["reasons"]["structure"] == "required_by_impact"
        assert "impact" not in saved["reasons"]
    else:
        assert saved["reasons"]["structure"] == "engine_unavailable"
        assert saved["reasons"]["impact"] == "requires_structure"
    for capability in ("search", "documentation"):
        if not available[capability]:
            assert saved["reasons"][capability] == "engine_unavailable"
    assert (await client.get(path)).json() == saved

    async def context_sessions():
        async with fixture_registry.sessions() as session:
            yield session

    monkeypatch.setattr(adapter, "get_agent_context_db", context_sessions)
    async with fixture_registry.sessions() as session:
        result = await adapter.execute("configuration_show", {"product_id": B}, {"user_id": "owner", "tenant_id": "org-a"}, session)
    assert json.loads(result["content"][0]["text"]) == saved
    monkeypatch.setenv("PRODUCT_CONTEXT_AVAILABLE_ENGINES", " search-v1, scip-v1, markdown-v1 ")
    restored = (await client.get(path)).json()
    assert restored["revision"] == saved["revision"] == 1
    assert restored["requested"] == saved["requested"]
    assert all(restored["effective"]["capabilities"].values())
    assert restored["reasons"] == {"structure": "required_by_impact"}
    assert "indexing" not in restored and "progress" not in restored
    resolve.assert_not_awaited()
    async with fixture_registry.sessions() as session:
        assert await session.scalar(text("SELECT COUNT(*) FROM product_context_configurations")) == 1
        assert await session.scalar(text("SELECT COUNT(*) FROM knowledge_assets WHERE status='registered'")) == 2


async def test_conflict_invalid_engine_and_source_scope(configuration_api):
    client, fixture_registry, resolve = configuration_api
    path = f"/agent-context/products/{B}/configuration"
    initial = (await client.put(path, json={"schema_version": 1, "expected_revision": 0})).json()
    assert initial["revision"] == 1
    foreign = "44444444-4444-4444-4444-444444444444"
    other_tenant = "55555555-5555-5555-5555-555555555555"
    async with fixture_registry.engine.begin() as connection:
        await connection.execute(
            text("""INSERT INTO knowledge_assets (id, asset_type, source_ref, tenant_id, product_id, status)
                VALUES (CAST(:id AS uuid), 'url', 'https://example.test/foreign', 'org-a', :product, 'registered')"""),
            {"id": foreign, "product": A},
        )
        await connection.execute(
            text("""INSERT INTO knowledge_assets (id, asset_type, source_ref, tenant_id, product_id, status)
                VALUES (CAST(:id AS uuid), 'doc', 'https://example.test/tenant-b', 'org-b', :product, 'registered')"""),
            {"id": other_tenant, "product": B},
        )
    invalid = {"schema_version": 1, "expected_revision": 0, "sources": [{"kind": "asset", "id": foreign}]}
    stale = await client.put(path, json=invalid)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "context_configuration_conflict"
    invalid["expected_revision"] = 1
    assert (await client.put(path, json=invalid)).status_code == 422
    invalid["sources"] = [{"kind": "asset", "id": other_tenant}]
    assert (await client.put(path, json=invalid)).status_code == 422
    unknown_engine = {"schema_version": 1, "expected_revision": 1, "engines": {"structure": "unregistered-v1"}}
    assert (await client.put(path, json=unknown_engine)).status_code == 422
    foreign_binding = {"schema_version": 1, "expected_revision": 1, "sources": [{"kind": "binding", "id": foreign}]}
    resolve.side_effect = HTTPException(409, "connection unavailable")
    assert (await client.put(path, json=foreign_binding)).status_code == 422
    assert (await client.get(path)).json() == initial
    async with fixture_registry.sessions() as session:
        assert (await session.scalar(text("SELECT COUNT(*) FROM product_context_configurations"))) == 1
        assert (await session.scalar(text("SELECT COUNT(*) FROM knowledge_assets"))) == 4


async def test_readonly_member_and_foreign_tenant_cannot_change_configuration(configuration_api):
    client, fixture_registry, resolve = configuration_api
    path = f"/agent-context/products/{B}/configuration"
    owner_view = (await client.get(path)).json()
    fixture_registry.actor = actor("outsider")
    member_view = await client.get(path)
    assert member_view.status_code == 200 and member_view.json()["can_configure"] is False
    denied = await client.put(path, json={"schema_version": 1, "expected_revision": 0})
    assert denied.status_code == 403
    fixture_registry.actor = actor("outsider", org="org-b")
    assert (await client.get(path)).status_code == 404
    assert (await client.put(path, json={"schema_version": 1, "expected_revision": 0})).status_code == 404
    fixture_registry.actor = actor("owner")
    assert (await client.get(path)).json() == owner_view
    resolve.assert_not_awaited()
    async with fixture_registry.sessions() as session:
        assert (await session.scalar(text("SELECT COUNT(*) FROM product_context_configurations"))) == 0


async def test_disable_is_not_source_deletion(configuration_api):
    client, fixture_registry, resolve = configuration_api
    path = f"/agent-context/products/{B}/configuration"
    sources = [
        {"kind": "binding", "id": "11111111-1111-1111-1111-111111111111"},
        {"kind": "asset", "id": "22222222-2222-2222-2222-222222222222"},
        {"kind": "asset", "id": "33333333-3333-3333-3333-333333333333"},
    ]
    first = await client.put(
        path, json={"expected_revision": 0, "sources": sources, "capabilities": {"search": True, "structure": True, "impact": True}}
    )
    assert first.status_code == 200, first.text
    assert first.json()["effective"]["capabilities"]["impact"] is True
    disabled = await client.put(
        path, json={"expected_revision": 1, "sources": sources, "capabilities": {"search": True, "structure": False, "impact": False}}
    )
    assert disabled.status_code == 200, disabled.text
    value = disabled.json()
    assert value["revision"] == 2 and value["requested"]["sources"] == sources
    assert value["effective"]["capabilities"]["impact"] is False
    assert value["effective"]["capabilities"]["structure"] is False
    assert value["reasons"] == {}
    assert value["coverage"] == "complete"
    async with fixture_registry.sessions() as session:
        history = (
            await session.execute(
                text("""SELECT revision, configuration FROM product_context_configurations
            WHERE tenant_id='org-a' AND product_id=:product ORDER BY revision"""),
                {"product": B},
            )
        ).all()
        assert [item.revision for item in history] == [1, 2]
        assert history[0].configuration["capabilities"]["structure"] is True
        assert history[1].configuration["capabilities"]["structure"] is False
        assets = (await session.execute(text("SELECT id, status FROM knowledge_assets ORDER BY id"))).all()
        assert len(assets) == 2 and all(asset.status == "registered" for asset in assets)
    resolve.side_effect = HTTPException(503, "connection unavailable")
    async with fixture_registry.engine.begin() as connection:
        await connection.execute(text("UPDATE knowledge_assets SET status='removed' WHERE id=:id"), {"id": sources[1]["id"]})
    view = (await client.get(path)).json()
    assert view["revision"] == 2 and view["requested"]["sources"] == sources
    assert view["coverage"] == "partial"
    assert [item["state"] for item in view["source_availability"]] == [
        "connection_unavailable",
        "read_invalidated",
        "available",
    ]
    assert "indexed" not in view and "progress" not in view
    revised = await client.put(
        path, json={"expected_revision": 2, "sources": sources, "capabilities": {"search": True, "structure": False, "documentation": False}}
    )
    assert revised.status_code == 200, revised.text
    assert revised.json()["revision"] == 3 and revised.json()["coverage"] == "partial"


async def test_admin_without_product_membership_cannot_persist_automatic_policy(configuration_api):
    client, fixture_registry, _ = configuration_api
    fixture_registry.actor = actor("member", admin=True)
    path = f"/agent-context/products/{B}/configuration"
    response = await client.put(path, json={"expected_revision": 0, "profile_sources": {"enabled": True}})
    assert response.status_code == 403, response.text
    assert "current Product team member" in response.json()["detail"]
    assert (await client.get(path)).json()["revision"] == 0
    # Ordinary administration remains available without granting background authority.
    response = await client.put(path, json={"expected_revision": 0})
    assert response.status_code == 200, response.text


def test_large_repository_compute_limit_is_opt_in_and_bounded():
    from pydantic import ValidationError

    assert Configuration().limits.compute_seconds == 300
    assert Configuration(limits={"compute_seconds": 7200}).limits.compute_seconds == 7200
    with pytest.raises(ValidationError):
        Configuration(limits={"compute_seconds": 7201})
