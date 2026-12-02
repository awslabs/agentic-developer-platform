"""Real PostgreSQL writers serialize owner grants against repository repins."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.auth import l5_owner_delegation
from src.auth.l5_transform_branch_scope import BRANCHES
from src.products import repository_pin
from src.products.models import Product, ProductSourceBinding
from src.shared.models.base import Base, utcnow
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from tests.products.test_l5_owner_delegation import consent_fixture as consent_fixture
from tests.products.test_l5_owner_delegation import l5_owner as l5_owner
from tests.products.test_repository_pin import NEW, OLD, observation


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


@pytest.fixture
async def repository_grant(consent_fixture, l5_owner, db_session, monkeypatch, app):  # noqa: F811
    fixture = consent_fixture
    app.include_router(repository_pin.router)
    mapping = ChannelTenantMap(
        org_id=l5_owner.org_id,
        provider="github",
        provider_scope_id="27",
        installation_id="17",
        ownership_disputed=False,
    )
    db_session.add(mapping)
    await db_session.flush()
    source = {
        "tenant_id": l5_owner.org_id,
        "project_id": fixture["project_id"],
        "source_connection_id": mapping.id,
        "record_type": "repository_commit",
        "record_id": "35",
        "record_revision": OLD,
    }
    binding = ProductSourceBinding(
        tenant_id=l5_owner.org_id,
        project_id=fixture["project_id"],
        kind="repository",
        provider="github",
        installation_id=mapping.id,
        namespace="27",
        native_id="35",
        desired={"source_revision": OLD},
        status="healthy",
    )
    binding.observed = observation(binding)["observed"]
    db_session.add(binding)
    for _, version in fixture["configurations"].values():
        version.settings = {**version.settings, "source_refs": [source]}
    await db_session.commit()
    monkeypatch.setattr("src.products.source_routes.assert_installation_owned_by", AsyncMock())

    async def verify(candidate, installation):
        return observation(candidate)

    monkeypatch.setattr(repository_pin, "observe_binding", verify)
    fixture.update(source=source, source_binding_id=binding.id, tenant_id=l5_owner.org_id)
    fixture["pin_path"] = fixture["path"].removesuffix("/services") + f"/bindings/{binding.id}/revision"
    return fixture


async def consent_request(client, fixture, service="security"):
    path = fixture["path"] + f"/{service}"
    preview = await client.get(path + "/delegation-scope")
    assert preview.status_code == 200, preview.text
    return (
        path + "/delegations",
        {"scope_digest": preview.json()["scope_digest"], "expires_at": (utcnow() + timedelta(hours=1)).isoformat()},
        {"If-Match": preview.headers["etag"], "Idempotency-Key": "repository_grant_concurrency_01"},
    )


async def repin(client, fixture):
    return await client.patch(
        fixture["pin_path"],
        json={"source_revision": NEW},
        headers={"If-Profile-Revision": "1", "Idempotency-Key": "concurrent_repository_repin_01"},
    )


async def assert_product_locked(engine, fixture):
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        with pytest.raises(DBAPIError) as failure:
            await db.scalar(select(Product).where(Product.id == fixture["product_id"]).with_for_update(nowait=True))
        assert failure.value.orig.sqlstate == "55P03"


async def test_repin_wins_then_old_source_grant_is_rejected(test_client, db_session, test_engine, repository_grant, monkeypatch):
    fixture = repository_grant
    path, body, headers = await consent_request(test_client, fixture)
    scanned, release, grant_previewed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_scan, original_preview = repository_pin._assert_no_active_grant, l5_owner_delegation.delegation_scope
    scans = 0

    async def pause_after_final_scan(db, binding):
        nonlocal scans
        await original_scan(db, binding)
        scans += 1
        if scans == 2:
            scanned.set()
            await asyncio.wait_for(release.wait(), 10)

    async def preview(*args, **kwargs):
        result = await original_preview(*args, **kwargs)
        grant_previewed.set()
        return result

    monkeypatch.setattr(repository_pin, "_assert_no_active_grant", pause_after_final_scan)
    monkeypatch.setattr(l5_owner_delegation, "delegation_scope", preview)
    pin_task = asyncio.create_task(repin(test_client, fixture))
    grant_task = None
    try:
        await asyncio.wait_for(scanned.wait(), 10)
        await assert_product_locked(test_engine, fixture)
        grant_task = asyncio.create_task(test_client.post(path, json=body, headers=headers))
        await asyncio.wait_for(grant_previewed.wait(), 10)
        release.set()
        pin_result, grant_result = await asyncio.wait_for(asyncio.gather(pin_task, grant_task), 10)
    finally:
        release.set()
        for task in (pin_task, grant_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (pin_task, grant_task) if task is not None), return_exceptions=True)
    assert pin_result.status_code == 200, pin_result.text
    assert grant_result.status_code == 412, grant_result.text
    assert grant_result.json()["detail"]["code"] == "delegation_scope_changed"
    assert await db_session.scalar(select(func.count()).select_from(CredentialServiceDelegation)) == 0
    binding = await db_session.get(ProductSourceBinding, (fixture["tenant_id"], fixture["source_binding_id"]), populate_existing=True)
    assert binding.desired["source_revision"] == NEW


async def test_grant_wins_then_repin_preserves_active_work(test_client, db_session, test_engine, repository_grant, monkeypatch):
    fixture = repository_grant
    path, body, headers = await consent_request(test_client, fixture)
    checked, release, provider_read = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_check = l5_owner_delegation._authorize_repository_pins

    async def pause_after_repository_check(backend, scope):
        await original_check(backend, scope)
        checked.set()
        await asyncio.wait_for(release.wait(), 10)

    async def verify(candidate, installation):
        provider_read.set()
        return observation(candidate)

    monkeypatch.setattr(l5_owner_delegation, "_authorize_repository_pins", pause_after_repository_check)
    monkeypatch.setattr(repository_pin, "observe_binding", verify)
    grant_task = asyncio.create_task(test_client.post(path, json=body, headers=headers))
    pin_task = None
    try:
        await asyncio.wait_for(checked.wait(), 10)
        await assert_product_locked(test_engine, fixture)
        pin_task = asyncio.create_task(repin(test_client, fixture))
        await asyncio.wait_for(provider_read.wait(), 10)
        release.set()
        grant_result, pin_result = await asyncio.wait_for(asyncio.gather(grant_task, pin_task), 10)
    finally:
        release.set()
        for task in (grant_task, pin_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (grant_task, pin_task) if task is not None), return_exceptions=True)
    assert grant_result.status_code == 200, grant_result.text
    assert pin_result.status_code == 409 and pin_result.json()["detail"]["code"] == "source_grant_active", pin_result.text
    grant = await db_session.scalar(select(CredentialServiceDelegation))
    assert grant.revoked_at is None and grant.sources[1]["record_revision"] == OLD
    binding = await db_session.get(ProductSourceBinding, (fixture["tenant_id"], fixture["source_binding_id"]), populate_existing=True)
    assert binding.desired["source_revision"] == OLD


@pytest.mark.parametrize(
    "service,capability,include_current,status",
    [
        ("devops", "release_readiness", True, 200),
        ("devops", "release_readiness", False, 412),
        ("devops", "investigation", True, 412),
        ("security", "code_review", True, 412),
    ],
)
async def test_only_existing_devops_release_exception_allows_historical_base(
    test_client,
    db_session,
    repository_grant,
    service,
    capability,
    include_current,
    status,
):
    fixture = repository_grant
    _, version = fixture["configurations"][service]
    references = [{**fixture["source"], "record_revision": NEW}]
    if include_current:
        references.append(fixture["source"])
    version.settings = {**version.settings, "source_refs": references, "capabilities": [capability]}
    await db_session.commit()
    path, body, headers = await consent_request(test_client, fixture, service)
    result = await test_client.post(path, json=body, headers=headers)
    assert result.status_code == status, result.text
    if status == 200:
        assert result.json()["sources"][1:] == references
    else:
        assert await db_session.scalar(select(func.count()).select_from(CredentialServiceDelegation)) == 0


async def test_transform_branch_consent_remains_explicit_and_unchanged(test_client, db_session, repository_grant):
    fixture = repository_grant
    _, version = fixture["configurations"]["transform"]
    settings = deepcopy(version.settings)
    settings["capabilities"] = ["refactor"]
    trigger = {
        "trigger_id": "reviewed-branch-schedule",
        "binding_id": "existing-transform-binding",
        "kind": "schedule",
        "enabled": True,
        "source_policy": "branch",
        "source_refs": [fixture["source"]],
        "branch_selector": {**fixture["source"], "record_type": "repository_branch", "record_revision": "release/current"},
        "capability": "refactor",
        "schedule": {"expression": "rate(1 day)"},
        "goal": {"kind": "refactor", "summary": "Improve the selected source"},
    }
    settings["triggers"] = [trigger]
    version.settings = settings
    await db_session.commit()
    path, body, headers = await consent_request(test_client, fixture, "transform")
    result = await test_client.post(path, json=body, headers=headers)
    assert result.status_code == 200, result.text
    branches = result.json()["execution_scope"][BRANCHES]
    assert len(branches) == 1 and branches[0]["branch_selector"] == trigger["branch_selector"]
    assert result.json()["sources"][1:] == [fixture["source"]]
