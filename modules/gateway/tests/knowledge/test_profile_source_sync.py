"""Exercise opt-in discovery and dispatch with real Product and registry rows."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, text

from src.knowledge import capability_configuration as configuration
from src.knowledge import product_source_routes, product_sources
from src.knowledge import profile_source_sync as sync
from src.products.models import ProductSourceBinding
from src.shared.models.organization import TeamMembership
from tests.knowledge.test_product_sources_postgres import BINDING, A, connected, migrate, pg_server, pg_url, registry  # noqa: F401


async def configure(r, *, enabled, exclusions=None):
    async with r.sessions() as db:
        revision, _ = await configuration.load(db, "org-a", A)
        return await configuration.save(
            db,
            "org-a",
            A,
            "member",
            configuration.ConfigurationUpdate(
                expected_revision=revision, profile_sources={"enabled": enabled, "excluded_binding_ids": exclusions or []}
            ),
        )


@pytest.fixture
async def configured(connected, monkeypatch):  # noqa: F811
    r = connected
    async with r.engine.begin() as db:
        await db.run_sync(lambda conn: migrate(conn, "020_product_context_configuration.py"))

    async def describe(source):
        name = "fixture/repo-" + source.binding.native_id
        return {"name": name, "source_ref": "https://github.com/" + name, "connection_name": "fixture", "app_id": "505"}

    monkeypatch.setattr(product_sources, "describe_source", describe)
    monkeypatch.setattr(product_source_routes, "describe_source", describe)
    return r


async def reconcile(r):
    async with r.sessions() as db, r.sessions() as gateway:
        return await sync.reconcile_product(db, gateway, "org-a", A, "member")


async def test_default_off_opt_in_idempotency_new_sources_and_disable(configured):
    r = configured
    assert (await reconcile(r))["queued"] == 0
    assert not r.messages
    await configure(r, enabled=True)
    assert (await reconcile(r))["queued"] == 1
    assert (await reconcile(r))["queued"] == 0
    assert len(r.messages) == 1
    assert r.messages[0]["scope"]["product_id"] == A
    async with r.sessions() as db:
        db.add(
            ProductSourceBinding(
                id="33333333-3333-3333-3333-333333333333",
                tenant_id="org-a",
                project_id="project-a",
                provider="github",
                kind="repository",
                installation_id="connection-a",
                namespace="101",
                native_id="404",
                desired={},
                status="healthy",
            )
        )
        await db.commit()
    assert (await reconcile(r))["queued"] == 1
    await configure(r, enabled=False)
    assert (await reconcile(r))["queued"] == 0
    async with r.sessions() as db:
        rows = (await db.execute(text("SELECT refresh_enabled, product_source FROM knowledge_assets"))).all()
        assert len(rows) == 2
        assert all(not row.refresh_enabled and row.product_source["profile_managed"] for row in rows)
    assert len(r.messages) == 2


async def test_exclusion_and_revocation_prevent_dispatch(configured):
    r = configured
    await configure(r, enabled=True, exclusions=[BINDING])
    assert (await reconcile(r))["queued"] == 0
    await configure(r, enabled=True)
    async with r.sessions() as db:
        await db.execute(delete(TeamMembership).where(TeamMembership.user_id == "member"))
        await db.commit()
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        await reconcile(r)
    assert not r.messages


async def test_registered_attempt_is_not_replayed_after_uncertain_dispatch(configured, monkeypatch):
    r = configured
    from src.knowledge import routes

    monkeypatch.setattr(routes, "dispatch_ingestion", AsyncMock(side_effect=RuntimeError("queue uncertain")))
    await configure(r, enabled=True)
    # The ordinary route preserves its row and returns a registered asset.
    await reconcile(r)
    await reconcile(r)
    assert routes.dispatch_ingestion.await_count == 1


async def test_excluded_policy_is_visible_and_disable_does_not_need_old_membership(configured):
    from fastapi import Response

    r = configured
    await configure(r, enabled=True)
    await reconcile(r)
    await configure(r, enabled=True, exclusions=[BINDING])
    await reconcile(r)
    async with r.sessions() as db, r.sessions() as gateway:
        page = await product_source_routes.list_product_sources(
            A, Response(), after=None, db=db, gateway_db=gateway, actor=sync.delegated_actor("org-a", "member")
        )
        assert page["items"][0]["profile_policy"] == "excluded"
        assert page["items"][0]["keep_updated"] is False
    await configure(r, enabled=False)
    async with r.sessions() as db, r.sessions() as gateway:
        result = await sync.reconcile_product(db, gateway, "org-a", A, "no-longer-a-member")
        assert result["queued"] == 0
