"""Real SQL coverage of Product source selection and unattended refresh authority."""

import json
import uuid
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Response
from sqlalchemy import delete, select, text, update

from src.auth.dependencies import get_current_user
from src.gitlab.home_models import ProductGitlabHome
from src.internal import ingestion_control_routes as control
from src.internal import ingestion_refresh_routes as refresh
from src.knowledge import dispatch, routes
from src.knowledge import product_source_routes as api
from src.knowledge import product_sources as sources
from src.knowledge.schemas import AssetCreateRequest
from src.products.models import Product, ProductOnboardingSession, ProductOperation, ProductProjectBinding, ProductSourceBinding, Project
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.models.base import Base, utcnow
from src.shared.models.organization import TeamMembership
from src.shared.models.vault import ChannelTenantMap, InstallationOwnershipConflict, InstallationRevocation, UserCredential
from tests.knowledge.test_product_postgres import A, B, actor, migrate, registry  # noqa: F401
from tests.migrations.conftest_postgres import pg_server, pg_url  # noqa: F401

BINDING = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
async def connected(registry, monkeypatch):  # noqa: F811
    r = registry
    await r.upgrade()
    tables = [
        ChannelTenantMap.__table__,
        InstallationRevocation.__table__,
        InstallationOwnershipConflict.__table__,
        UserCredential.__table__,
        Project.__table__,
        ProductProjectBinding.__table__,
        ProductGitlabHome.__table__,
        ProductSourceBinding.__table__,
    ]
    async with r.engine.begin() as db:
        await db.run_sync(lambda conn: Base.metadata.create_all(conn, tables=tables))
        await db.run_sync(lambda conn: migrate(conn, "017_product_source_refresh.py"))
    async with r.sessions() as db:
        db.add(ChannelTenantMap(id="connection-a", org_id="org-a", provider="github", provider_scope_id="101", installation_id="202"))
        for product, project, binding in ((A, "project-a", BINDING), (B, "project-b", OTHER)):
            db.add(Project(id=project, tenant_id="org-a", name=project, owner_user_id="owner"))
            await db.flush()
            db.add(ProductProjectBinding(id="relationship-" + project, tenant_id="org-a", product_id=product, project_id=project, provenance={}))
            db.add(
                ProductSourceBinding(
                    id=binding,
                    tenant_id="org-a",
                    project_id=project,
                    kind="repository",
                    provider="github",
                    installation_id="connection-a",
                    namespace="101",
                    native_id="303",
                    desired={},
                    status="healthy",
                )
            )
        await db.commit()
    monkeypatch.setattr(sources, "app_credentials", lambda: ("505", "synthetic-app-key"))
    monkeypatch.setattr(
        sources,
        "describe_source",
        AsyncMock(
            return_value={
                "name": "fixture/service",
                "source_ref": "https://github.com/fixture/service",
                "connection_name": "fixture",
                "app_id": "505",
            }
        ),
    )
    monkeypatch.setattr(api, "describe_source", sources.describe_source)
    monkeypatch.setattr(control, "admit_source", AsyncMock())
    monkeypatch.setattr(dispatch, "admit_source", AsyncMock())
    monkeypatch.setenv("AGENT_RUN_CREDENTIAL_KEY", "synthetic-product-source-grant-key")
    monkeypatch.setenv("INGESTION_QUEUE_URL", "https://queue.invalid/knowledge")
    r.messages = []
    queue = Mock()
    queue.send_message.side_effect = lambda **kw: r.messages.append(json.loads(kw["MessageBody"])) or {"MessageId": "fixture"}
    monkeypatch.setattr(dispatch, "get_sqs_client", lambda: queue)
    monkeypatch.setattr(routes, "dispatch_ingestion", dispatch.dispatch_ingestion)
    monkeypatch.setattr(refresh, "dispatch_ingestion", dispatch.dispatch_ingestion)
    return r


async def add(r, *, binding=BINDING, keep_updated=False, user="member", product=A, profile_managed=False):
    async with r.sessions() as db, r.sessions() as gateway:
        return await routes.register_asset(
            AssetCreateRequest(
                asset_type="repo",
                source_ref="https://github.com/fixture/service",
                scope="product",
                product_id=product,
                source_binding_id=binding,
                keep_updated=keep_updated,
            ),
            db,
            gateway,
            actor(user),
            profile_managed=profile_managed,
        )


async def finish(r, asset):
    async with r.sessions() as db:
        await db.execute(text("UPDATE knowledge_assets SET status='complete',updated_at=NOW()-INTERVAL '2 days' WHERE id=:id"), {"id": asset.id})
        await db.commit()


async def tick(r):
    async with r.sessions() as db, r.sessions() as gateway:
        return await refresh.refresh_registered(refresh.RefreshRequest(), db, gateway)


async def listing(r, user="member"):
    async with r.sessions() as db, r.sessions() as gateway:
        return await api.list_product_sources(A, Response(), None, db, gateway, actor(user))


async def test_selected_connection_owns_grant_and_worker_gets_only_one_repo_token(connected, monkeypatch):
    r = connected
    asset = await add(r, keep_updated=True)
    assert asset.product_id == A and asset.owner_sub is None
    routes.validate_repo_accessibility.assert_not_awaited()
    message = r.messages[0]
    assert message["installation_id"] == 202
    assert message["scope"] == {"tenant_id": "org-a", "owner_sub": None, "project_id": None, "product_id": A, "visibility": "product"}
    mint = AsyncMock(return_value=("synthetic-one-repo-token", "2099-01-01T00:00:00Z"))
    monkeypatch.setattr(sources, "mint_installation_token_with_expiry", mint)
    legacy = AsyncMock(side_effect=AssertionError("Product sources must use their selected ADP App"))
    monkeypatch.setattr(control, "_get_ops_app_credentials", legacy)
    async with r.sessions() as db, r.sessions() as gateway:
        result = await control.ingestion_control(
            control.IngestionCommand(
                callback_grant=message["callback_grant"],
                operation="bootstrap",
                arguments={"receipt_handle": "synthetic-receipt"},
            ),
            db,
            gateway,
        )
    assert result["result"]["github_token"] == "synthetic-one-repo-token"
    mint.assert_awaited_once_with("505", "synthetic-app-key", 202, repository_ids=[303], permissions={"contents": "read", "metadata": "read"})
    legacy.assert_not_awaited()
    async with r.sessions() as db:
        row = (await db.execute(text("SELECT product_source,refresh_enabled FROM knowledge_assets WHERE id=:id"), {"id": asset.id})).one()
        assert row.product_source["authorized_by"] == "member"
        assert row.product_source["service_id"] == "knowledge-ingestion"
        assert row.refresh_enabled is True


async def test_pinned_source_requires_worker_support_and_keeps_grant_pin(connected, monkeypatch):
    r = connected
    async with r.sessions() as db:
        await db.execute(
            update(ProductSourceBinding)
            .where(ProductSourceBinding.id == BINDING)
            .values(desired={"source_revision": "a" * 40}, observed={"source_revision": "b" * 40})
        )
        await db.commit()
    await add(r)
    mint = AsyncMock(return_value=("synthetic-one-repo-token", "2099-01-01T00:00:00Z"))
    monkeypatch.setattr(sources, "mint_installation_token_with_expiry", mint)
    async with r.sessions() as db, r.sessions() as gateway:
        command = dict(callback_grant=r.messages[0]["callback_grant"], operation="bootstrap")
        with pytest.raises(HTTPException) as rejected:
            await control.ingestion_control(control.IngestionCommand(**command, arguments={"receipt_handle": "receipt"}), db, gateway)
        assert rejected.value.detail["code"] == "pinned_source_worker_upgrade_required"
        mint.assert_not_awaited()
        result = await control.ingestion_control(
            control.IngestionCommand(**command, arguments={"receipt_handle": "receipt", "revision_pins": True}), db, gateway
        )
        assert result["result"]["source_revision"] == "a" * 40
        source = await sources.resolve_source(gateway, "org-a", A, BINDING)
        grant = {**sources.source_identity(source), "app_id": "505"}
        assert grant["pinned_revision"] == "a" * 40
        for desired in ({"source_revision": "c" * 40}, {}):
            source.binding.desired = desired
            await gateway.flush()
            with pytest.raises(HTTPException):
                await sources.current_grant(gateway, "org-a", A, grant)


async def test_refresh_is_explicit_and_survives_importer_membership_removal(connected):
    r = connected
    asset = await add(r)
    await finish(r, asset)
    assert (await tick(r))["queued"] == 0
    async with r.sessions() as db, r.sessions() as gateway:
        await api.update_refresh(asset.id, api.RefreshSettings(enabled=True, revision=1), db, gateway, actor())
    async with r.sessions() as db:
        await db.execute(delete(TeamMembership).where(TeamMembership.user_id == "member"))
        await db.commit()
    assert (await tick(r)) == {"queued": 1, "blocked": 0, "after": None}
    assert (await tick(r))["queued"] == 0
    with pytest.raises(HTTPException):
        await listing(r)
    # Another current Product member still sees Product-owned information.
    view = await listing(r, "peer")
    assert view["items"][0]["asset_id"] == asset.id
    assert view["items"][0]["keep_updated"] is True


@pytest.mark.parametrize(
    "change", ["unlink", "archive_product", "archive_project", "move_project", "connection_tenant", "installation", "generation", "revoke"]
)
async def test_changed_source_stops_refresh_and_worker_operations(connected, change):
    r = connected
    asset = await add(r, keep_updated=True)
    async with r.sessions() as db:
        changes = {
            "unlink": update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(unlinked_at=utcnow(), status="unlinked"),
            "archive_product": update(Product).where(Product.id == A).values(archived_at=utcnow()),
            "archive_project": update(Project).where(Project.id == "project-a").values(archived_at=utcnow()),
            "move_project": update(ProductProjectBinding).where(ProductProjectBinding.project_id == "project-a").values(valid_to=utcnow()),
            "connection_tenant": update(ChannelTenantMap).values(org_id="org-b"),
            "installation": update(ChannelTenantMap).values(installation_id="999"),
            "generation": update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(generation=2),
            "revoke": update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(status="revoked"),
        }
        await db.execute(changes[change])
        await db.commit()
    async with r.sessions() as db, r.sessions() as gateway:
        with pytest.raises(HTTPException):
            await control.ingestion_control(
                control.IngestionCommand(
                    callback_grant=r.messages[0]["callback_grant"],
                    operation="vectors.put",
                    arguments={},
                ),
                db,
                gateway,
            )
    await finish(r, asset)
    result = await tick(r)
    assert result["queued"] == 0 and result["blocked"] == 1
    async with r.sessions() as db:
        error = await db.scalar(text("SELECT refresh_error FROM knowledge_assets WHERE id=:id"), {"id": asset.id})
        assert error and "source" in error.lower()


async def test_revoked_installation_and_personal_connection_are_not_service_authority(connected):
    r = connected
    async with r.sessions() as db:
        db.add(InstallationRevocation(installation_id="202", org_id="org-a"))
        await db.commit()
    with pytest.raises(HTTPException):
        await add(r)
    async with r.sessions() as db:
        await db.execute(delete(InstallationRevocation))
        await db.execute(update(ChannelTenantMap).values(provider_scope_id="personal:101:member", installed_by_user_id="member"))
        await db.commit()
    with pytest.raises(HTTPException):
        await add(r)
    assert not r.messages


async def test_product_and_human_boundaries_are_checked_before_source_use(connected):
    r = connected
    with pytest.raises(HTTPException):
        await add(r, binding=OTHER)
    with pytest.raises(HTTPException):
        await add(r, user="outsider")
    assert not r.messages
    result = await listing(r)
    assert [item["binding_id"] for item in result["items"]] == [BINDING]


async def test_refresh_settings_are_versioned_and_disabled_source_stays_disabled(connected):
    r = connected
    asset = await add(r, keep_updated=True)
    async with r.sessions() as db, r.sessions() as gateway:
        result = await api.update_refresh(asset.id, api.RefreshSettings(enabled=False, revision=1), db, gateway, actor())
        assert result == {"enabled": False, "revision": 2}
    async with r.sessions() as db, r.sessions() as gateway:
        with pytest.raises(HTTPException) as error:
            await api.update_refresh(asset.id, api.RefreshSettings(enabled=True, revision=1), db, gateway, actor())
        assert error.value.status_code == 409
    await finish(r, asset)
    assert (await tick(r))["queued"] == 0
    source = (await listing(r))["items"][0]
    assert source["keep_updated"] is False and source["revision"] == 2


async def test_existing_product_import_is_connected_without_duplicate_or_reindex(connected, monkeypatch):
    r = connected
    async with r.sessions() as db, r.sessions() as gateway:
        old = await routes.register_asset(
            AssetCreateRequest(
                asset_type="repo",
                source_ref="https://github.com/fixture/service",
                scope="product",
                product_id=A,
            ),
            db,
            gateway,
            actor(),
        )
    await finish(r, old)
    monkeypatch.setenv("ASSET_QUOTA_PRODUCT_REPO", "1")  # Reusing an entry consumes no additional quota.
    connected_asset = await add(r, keep_updated=True)
    assert connected_asset.id == old.id
    assert len(r.messages) == 1
    again = await add(r, keep_updated=True)
    assert again.id == old.id
    assert (await listing(r))["items"][0]["last_refreshed_at"] is not None


async def test_source_grants_cannot_be_injected_through_user_metadata(connected):
    r = connected
    async with r.sessions() as db, r.sessions() as gateway:
        asset = await routes.register_asset(
            AssetCreateRequest(
                asset_type="repo",
                source_ref="https://github.com/fixture/service",
                scope="product",
                product_id=A,
                metadata={"product_source": {"binding_id": OTHER}, "refresh_enabled": True},
            ),
            db,
            gateway,
            actor(),
        )
        assert await db.scalar(text("SELECT product_source FROM knowledge_assets WHERE id=:id"), {"id": asset.id}) is None


async def test_source_routes_share_registration_and_refresh_authority(connected):
    r = connected
    app = FastAPI()
    app.include_router(routes._router)

    async def session():
        async with r.sessions() as db:
            yield db

    app.dependency_overrides[get_agent_context_db] = session
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.get(f"/agent-context/products/{A}/sources")
        assert response.status_code == 200, response.text
        assert response.json()["items"][0]["name"] == "fixture/service"
        response = await client.post(
            f"/agent-context/products/{A}/sources/{BINDING}",
            json={
                "source_ref": "https://github.com/fixture/service",
                "keep_updated": True,
            },
        )
        assert response.status_code == 201, response.text
        asset = response.json()
        assert asset["product_id"] == A and asset["owner_sub"] is None
        response = await client.patch(f"/agent-context/assets/{asset['id']}/refresh", json={"enabled": False, "revision": 1})
        assert response.status_code == 200, response.text
        assert response.json() == {"enabled": False, "revision": 2}
        response = await client.get(f"/agent-context/products/{A}/sources")
        assert response.status_code == 200
        assert response.json()["items"][0]["keep_updated"] is False


async def test_index_request_freezes_authorized_product_and_replays_original_receipt(connected):
    r = connected
    async with r.engine.begin() as db:
        await db.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[ProductOnboardingSession.__table__, ProductOperation.__table__]))
        await db.run_sync(lambda conn: migrate(conn, "018_product_context_storage.py"))
        await db.run_sync(lambda conn: migrate(conn, "020_product_context_configuration.py"))
    asset = await add(r, keep_updated=True)
    async with r.sessions() as db:
        await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(observed={"source_revision": "source-r1"}))
        await db.execute(
            text("""INSERT INTO product_context_configurations
            (tenant_id, product_id, revision, schema_version, configuration, updated_by)
            VALUES ('org-a', :product, 1, 1, CAST(:configuration AS jsonb), 'owner')"""),
            {
                "product": A,
                "configuration": json.dumps({"sources": [{"kind": "binding", "id": BINDING}]}),
            },
        )
        await db.commit()

    app = FastAPI()
    app.include_router(routes._router)

    async def session():
        async with r.sessions() as db:
            yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_agent_context_db] = session
    app.dependency_overrides[get_current_user] = actor
    url = f"/agent-context/products/{A}/index-requests"
    request = {
        "project_id": "project-a",
        "profile_revision": "1",
        "configuration_revision": 1,
        "sources": [{"source_id": BINDING, "binding_generation": 1, "native_revision": "source-r1"}],
        "idempotency_key": "unique-index-request-1",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        first = await client.post(url, json=request)
        assert first.status_code == 202, first.text
        receipt = first.json()
        assert receipt["project_id"] == "project-a"
        assert receipt["sources"] == request["sources"]
        assert set(receipt["run_ids"]) == {BINDING}
        assert first.headers["Location"] == receipt["status_url"]
        assert (await client.post(url, json=request)).json() == receipt
        conflict = await client.post(url, json={**request, "profile_revision": "r2"})
        assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "idempotency_conflict"
        status = await client.get(receipt["status_url"])
        assert status.status_code == 200 and status.json()["source_states"] == {BINDING: "queued"}

        async with r.sessions() as db:
            await db.execute(
                text("INSERT INTO index_runs (id, status, started_at) VALUES (CAST(:id AS uuid), 'running', NOW())"),
                {"id": receipt["run_ids"][BINDING]},
            )
            await db.commit()
        running = (await client.get(receipt["status_url"])).json()
        assert running["source_states"] == {BINDING: "running"} and running["state"] == "running"

        async with r.sessions() as db:
            await db.execute(update(Product).where(Product.id == A).values(revision=2))
            await db.commit()
        assert (await client.post(url, json=request)).json() == receipt
        assert (await client.post(url, json={**request, "idempotency_key": "unique-index-request-2"})).status_code == 409

        app.dependency_overrides[get_current_user] = lambda: actor("outsider")
        assert (await client.get(receipt["status_url"])).status_code == 404
        assert (await client.post(url, json=request)).status_code == 404

    async with r.sessions() as db:
        saved = await db.scalar(text("SELECT count(*) FROM product_operations WHERE operation='indexProductContext'"))
        assert saved == 1
        assert await db.scalar(text("SELECT count(*) FROM knowledge_assets WHERE id=:id"), {"id": asset.id}) == 1


async def test_index_request_rejects_unconfigured_stale_or_foreign_sources(connected):
    r = connected
    async with r.engine.begin() as db:
        await db.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[ProductOnboardingSession.__table__, ProductOperation.__table__]))
        await db.run_sync(lambda conn: migrate(conn, "018_product_context_storage.py"))
        await db.run_sync(lambda conn: migrate(conn, "020_product_context_configuration.py"))
    await add(r)
    async with r.sessions() as db:
        await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(observed={"source_revision": "source-r1"}))
        await db.execute(
            text("""INSERT INTO product_context_configurations
            (tenant_id, product_id, revision, schema_version, configuration, updated_by)
            VALUES ('org-a', :product, 1, 1, CAST(:configuration AS jsonb), 'owner')"""),
            {
                "product": A,
                "configuration": json.dumps({"sources": [{"kind": "binding", "id": BINDING}]}),
            },
        )
        await db.commit()
    app = FastAPI()
    app.include_router(routes._router)

    async def session():
        async with r.sessions() as db:
            yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_agent_context_db] = session
    app.dependency_overrides[get_current_user] = actor
    request = {
        "project_id": "project-a",
        "profile_revision": "1",
        "configuration_revision": 1,
        "sources": [{"source_id": BINDING, "binding_generation": 1, "native_revision": "source-r1"}],
        "idempotency_key": "unique-index-request-3",
    }
    url = f"/agent-context/products/{A}/index-requests"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        assert (await client.post(url, json={**request, "project_id": "project-b"})).status_code == 404
        assert (await client.post(url, json={**request, "configuration_revision": 2})).status_code == 409
        assert (await client.post(url, json={**request, "sources": [{**request["sources"][0], "native_revision": "old"}]})).status_code == 409
        assert (await client.post(url, json={**request, "sources": [{**request["sources"][0], "source_id": OTHER}]})).status_code == 409
        assert (await client.post(url, json={**request, "sources": request["sources"] * 2})).status_code == 422
    async with r.sessions() as db:
        assert await db.scalar(text("SELECT count(*) FROM product_operations WHERE operation='indexProductContext'")) == 0


async def test_index_request_scheduler_and_bootstrap_share_frozen_run(connected, monkeypatch):
    r = connected
    async with r.engine.begin() as db:
        await db.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[ProductOnboardingSession.__table__, ProductOperation.__table__]))
        await db.run_sync(lambda conn: migrate(conn, "018_product_context_storage.py"))
        await db.run_sync(lambda conn: migrate(conn, "020_product_context_configuration.py"))
    asset = await add(r, keep_updated=True)
    await finish(r, asset)
    revision = "a" * 40
    async with r.sessions() as db:
        await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(observed={"source_revision": revision}))
        await db.execute(
            text("""INSERT INTO product_context_configurations
            (tenant_id, product_id, revision, schema_version, configuration, updated_by)
            VALUES ('org-a', :product, 1, 1, CAST(:configuration AS jsonb), 'owner')"""),
            {
                "product": A,
                "configuration": json.dumps(
                    {
                        "sources": [{"kind": "binding", "id": BINDING}],
                        "capabilities": {"search": True, "structure": True, "documentation": True, "impact": False},
                        "engines": {"search": "search-v1", "structure": "scip-v1", "documentation": "markdown-v1"},
                        "limits": {"compute_seconds": 300, "model_tokens": 8192, "concurrency": 1},
                    }
                ),
            },
        )
        await db.commit()

    app = FastAPI()
    app.include_router(routes._router)

    async def session():
        async with r.sessions() as db:
            yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_agent_context_db] = session
    app.dependency_overrides[get_current_user] = actor
    monkeypatch.setattr(sources, "source_token", AsyncMock(return_value="fixture-token"))
    url = f"/agent-context/products/{A}/index-requests"
    request = {
        "project_id": "project-a",
        "profile_revision": "1",
        "configuration_revision": 1,
        "sources": [{"source_id": BINDING, "binding_generation": 1, "native_revision": revision}],
        "idempotency_key": "unique-index-request-scheduled",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        receipt_response = await client.post(url, json=request)
        assert receipt_response.status_code == 202, receipt_response.text
        receipt = receipt_response.json()
        assert (await tick(r))["queued"] == 1
        assert len(r.messages) == 2
        assert (await tick(r))["queued"] == 0
        assert len(r.messages) == 2
        async with r.sessions() as db, r.sessions() as gateway:
            plan = await control.ingestion_control(
                control.IngestionCommand(
                    callback_grant=r.messages[-1]["callback_grant"],
                    operation="bootstrap",
                    arguments={"receipt_handle": "fixture-receipt"},
                ),
                db,
                gateway,
            )
        authorized = plan["result"]["context_plan"]
        assert authorized["configuration_revision"] == 1
        assert authorized["configuration"]["capabilities"]["structure"] is True
        assert authorized["run_id"] == receipt["run_ids"][BINDING]
        admission = {
            "producer": "structure",
            "producer_version": "scip-v1",
            "source_revision": revision,
            "binding_generation": 1,
            "configuration_revision": 1,
        }
        from src.knowledge import understanding_admission

        admitted = AsyncMock(return_value={"publication_id": "fixture-publication"})
        monkeypatch.setattr(understanding_admission, "admit", admitted)
        async with r.sessions() as db, r.sessions() as gateway:
            compatible = await control.ingestion_control(
                control.IngestionCommand(
                    callback_grant=r.messages[-1]["callback_grant"],
                    operation="understanding.admit",
                    arguments=admission,
                ),
                db,
                gateway,
            )
            assert compatible["result"] == {"publication_id": "fixture-publication"}
            admitted.assert_awaited_once()
            for changed in ({"producer_version": "scip-v2"}, {"source_revision": "b" * 40}, {"binding_generation": 2}, {"configuration_revision": 2}):
                with pytest.raises(HTTPException) as incompatible:
                    await control.ingestion_control(
                        control.IngestionCommand(
                            callback_grant=r.messages[-1]["callback_grant"],
                            operation="understanding.admit",
                            arguments={**admission, **changed},
                        ),
                        db,
                        gateway,
                    )
                assert incompatible.value.status_code == 403
            admitted.assert_awaited_once()
        assert (await client.post(url, json=request)).json() == receipt
        async with r.sessions() as db, r.sessions() as gateway:
            await db.execute(
                text("INSERT INTO index_runs (id,status,started_at) VALUES (CAST(:id AS uuid),'running',NOW())"),
                {
                    "id": authorized["run_id"],
                },
            )
            await db.execute(
                text("""INSERT INTO index_run_stages (run_id,stage,status,started_at)
                VALUES (CAST(:run AS uuid),'clone','running',NOW())"""),
                {"run": authorized["run_id"]},
            )
            await db.commit()
            with pytest.raises(HTTPException) as active:
                await control.ingestion_control(
                    control.IngestionCommand(
                        callback_grant=r.messages[-1]["callback_grant"],
                        operation="bootstrap",
                        arguments={"receipt_handle": "fixture-receipt"},
                    ),
                    db,
                    gateway,
                )
            assert active.value.status_code == 409 and active.value.detail["code"] == "index_worker_active"
        async with r.sessions() as db, r.sessions() as gateway:
            await db.execute(text("UPDATE index_runs SET status='complete' WHERE id=CAST(:id AS uuid)"), {"id": authorized["run_id"]})
            await db.execute(text("UPDATE knowledge_assets SET status='complete' WHERE id=:asset"), {"asset": asset.id})
            await db.commit()
            sources.source_token.reset_mock()
            finished = await control.ingestion_control(
                control.IngestionCommand(
                    callback_grant=r.messages[-1]["callback_grant"],
                    operation="bootstrap",
                    arguments={"receipt_handle": "fixture-receipt"},
                ),
                db,
                gateway,
            )
        assert finished["result"]["context_plan"]["completed"] is True
        assert "github_token" not in finished["result"]
        sources.source_token.assert_not_awaited()
        status = (await client.get(receipt["status_url"])).json()
        assert status["source_states"] == {BINDING: "complete"} and status["state"] == "complete"
        async with r.sessions() as db, r.sessions() as gateway:
            await db.execute(text("UPDATE index_runs SET status='partial' WHERE id=CAST(:run AS uuid)"), {"run": authorized["run_id"]})
            await db.commit()
            partial = await control.ingestion_control(
                control.IngestionCommand(
                    callback_grant=r.messages[-1]["callback_grant"],
                    operation="bootstrap",
                    arguments={"receipt_handle": "fixture-receipt"},
                ),
                db,
                gateway,
            )
            assert partial["result"]["context_plan"]["completed"] is True
            assert "github_token" not in partial["result"]
            sources.source_token.assert_not_awaited()
            await db.execute(
                text("""UPDATE knowledge_assets SET ingestion_attempt_id=NULL,
                callback_grant_sha256=NULL WHERE id=:asset"""),
                {"asset": asset.id},
            )
            await db.commit()
            with pytest.raises(HTTPException) as late:
                await control.ingestion_control(
                    control.IngestionCommand(
                        callback_grant=r.messages[-1]["callback_grant"],
                        operation="bootstrap",
                        arguments={"receipt_handle": "fixture-receipt"},
                    ),
                    db,
                    gateway,
                )
            assert late.value.status_code == 403


async def test_product_context_recovery_deadline_and_original_receipts(connected):
    from datetime import timedelta

    from src.knowledge.index_request_routes import get_index_request

    r = connected
    async with r.engine.begin() as db:
        await db.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[ProductOnboardingSession.__table__, ProductOperation.__table__]))
        await db.run_sync(lambda conn: migrate(conn, "018_product_context_storage.py"))
    asset = await add(r, keep_updated=True)
    await finish(r, asset)
    expired = utcnow() - timedelta(minutes=1)
    operations = []
    async with r.sessions() as gateway:
        for index, status in enumerate(("running", "complete")):
            operation_id = str(uuid.uuid4())
            run_id = str(uuid.uuid5(uuid.uuid5(uuid.UUID(operation_id), BINDING), asset.id))
            receipt = {
                "operation_id": operation_id,
                "project_id": "project-a",
                "profile_revision": "1",
                "configuration_revision": 1,
                "sources": [{"source_id": BINDING, "binding_generation": 1, "native_revision": "a" * 40}],
                "run_ids": {BINDING: run_id},
                "state": "queued",
                "status_url": f"/agent-context/products/{A}/index-requests/{operation_id}",
            }
            gateway.add(
                ProductOperation(
                    id=operation_id,
                    tenant_id="org-a",
                    actor_id="member",
                    product_id=A,
                    project_id="project-a",
                    operation="indexProductContext",
                    key_hash=str(index) * 64,
                    request_hash=str(index) * 64,
                    request={},
                    receipt=receipt,
                    state="running",
                    retry_at=expired,
                    expires_at=utcnow() + timedelta(days=1),
                )
            )
            operations.append((operation_id, run_id, status, receipt))
        await gateway.commit()
    async with r.sessions() as db:
        for _, run_id, status, _ in operations:
            await db.execute(
                text("INSERT INTO index_runs (id,status,started_at) VALUES (CAST(:id AS uuid),:status,NOW())"),
                {
                    "id": run_id,
                    "status": status,
                },
            )
        await db.commit()
    async with r.sessions() as db, r.sessions() as gateway:
        assert await refresh.schedule_index_requests(db, gateway) == 0
        await db.commit()
        states = (await db.execute(text("SELECT id,status FROM index_runs"))).all()
        assert {str(row.id): row.status for row in states} == {
            operations[0][1]: "incomplete",
            operations[1][1]: "complete",
        }
        assert (await gateway.get(ProductOperation, {"tenant_id": "org-a", "id": operations[0][0]})).state == "failed"
        assert (await gateway.get(ProductOperation, {"tenant_id": "org-a", "id": operations[1][0]})).state == "succeeded"
        for operation_id, _, _, receipt in operations:
            assert (await gateway.get(ProductOperation, {"tenant_id": "org-a", "id": operation_id})).receipt == receipt
            status = await get_index_request(A, operation_id, Response(), db, gateway, actor())
            assert status["deadline_at"] == expired.isoformat()
            assert status["source_states"] == {
                BINDING: "incomplete" if operation_id == operations[0][0] else "complete",
            }


async def test_product_context_checkpoint_rejects_incompatible_revisions(monkeypatch):
    from src.knowledge import product_storage, understanding_admission
    from src.knowledge.ingestion_authority import IngestionAuthority
    from src.knowledge.ingestion_catalog import catalog_command

    authority = IngestionAuthority(
        asset_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        asset_type="repo",
        source_ref="https://github.com/fixture/service",
        tenant_id="org-a",
        owner_sub=None,
        project_id=None,
        product_id=A,
        installation_id=None,
    )
    db = AsyncMock()
    db.scalar.return_value = {
        "binding_generation": 2,
        "source_revision": "b" * 40,
        "configuration_revision": 3,
        "configuration": {"engines": {"structure": "scip-v3"}},
    }
    compatible = {
        "stage": "scip_structural",
        "producer": "structure",
        "producer_version": "scip-v3",
        "binding_generation": 2,
        "source_revision": "b" * 40,
        "source_hash": "c" * 64,
        "configuration_revision": 3,
    }
    for changed in ({"binding_generation": 1}, {"source_revision": "a" * 40}, {"producer_version": "scip-v2"}, {"configuration_revision": 2}):
        with pytest.raises(HTTPException) as denied:
            await catalog_command(db, authority, "checkpoint_stage", {**compatible, **changed})
        assert denied.value.status_code == 403
    db.execute.assert_not_awaited()

    artifact = {
        "bucket": "fixture",
        "object_key": f"content/tenants/org-a/products/{A}/assets/{authority.asset_id}/attempts/{authority.attempt_id}/fixture.json",
        "version_id": "version-1",
        "sha256": "d" * 64,
    }
    publication_id = str(uuid.uuid4())
    db.execute.return_value = Mock()
    db.execute.return_value.mappings.return_value.first.return_value = {
        "id": publication_id,
        "attempt_id": authority.attempt_id,
        "artifact_manifest": [artifact],
    }
    storage = object()
    verification = Mock(return_value={})
    monkeypatch.setattr(product_storage, "load_storage", AsyncMock(return_value=storage))
    monkeypatch.setattr(understanding_admission, "verified_objects", verification)
    result = await catalog_command(db, authority, "checkpoint_stage", compatible)
    assert result == {"publication_id": publication_id, "artifacts": [artifact]}
    verification.assert_called_once()
    assert verification.call_args.args[0:2] == (authority, storage)
    assert db.execute.await_count == 3


async def test_documentation_checkpoint_requires_current_structural_publication(monkeypatch):
    from src.knowledge import product_storage, understanding_admission
    from src.knowledge.ingestion_authority import IngestionAuthority
    from src.knowledge.ingestion_catalog import catalog_command

    monkeypatch.setattr(product_storage, "load_storage", AsyncMock(return_value=object()))

    authority = IngestionAuthority(
        asset_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        asset_type="repo",
        source_ref="https://github.com/fixture/service",
        tenant_id="org-a",
        owner_sub=None,
        project_id=None,
        product_id=A,
        installation_id=None,
    )
    structural_id, documentation_id = str(uuid.uuid4()), str(uuid.uuid4())
    plan = {
        "binding_generation": 1,
        "source_revision": "a" * 40,
        "configuration_revision": 1,
        "configuration": {
            "capabilities": {"structure": True, "impact": False},
            "engines": {"structure": "scip-v1", "documentation": "markdown-v1"},
        },
    }
    identity = {
        "stage": "deepwiki",
        "producer": "documentation",
        "producer_version": "markdown-v1",
        "binding_generation": 1,
        "source_revision": "a" * 40,
        "source_hash": "b" * 64,
        "configuration_revision": 1,
    }
    db = AsyncMock()
    db.scalar.side_effect = [plan, uuid.UUID(structural_id)]
    assert (
        await catalog_command(
            db,
            authority,
            "checkpoint_stage",
            {
                **identity,
                "dependencies": {"structure": str(uuid.uuid4())},
            },
        )
        is None
    )
    db.execute.assert_not_awaited()

    artifact = {
        "bucket": "fixture",
        "object_key": f"content/tenants/org-a/products/{A}/assets/{authority.asset_id}/attempts/{authority.attempt_id}/fixture.json",
        "version_id": "version-1",
        "sha256": "c" * 64,
    }
    db.scalar.side_effect = [
        plan,
        uuid.UUID(structural_id),
        {
            "publication_id": documentation_id,
            "structure_publication_id": structural_id,
        },
    ]
    db.execute.return_value = Mock()
    db.execute.return_value.mappings.return_value.first.return_value = {
        "id": documentation_id,
        "attempt_id": authority.attempt_id,
        "artifact_manifest": [artifact],
    }
    monkeypatch.setattr(understanding_admission, "verified_objects", Mock(return_value={}))
    result = await catalog_command(
        db,
        authority,
        "checkpoint_stage",
        {
            **identity,
            "dependencies": {"structure": structural_id},
        },
    )
    assert result["publication_id"] == documentation_id
    assert db.execute.await_count == 3

    db.scalar.side_effect = [
        plan,
        uuid.UUID(structural_id),
        {
            "publication_id": documentation_id,
            "structure_publication_id": str(uuid.uuid4()),
        },
    ]
    assert (
        await catalog_command(
            db,
            authority,
            "checkpoint_stage",
            {
                **identity,
                "dependencies": {"structure": structural_id},
            },
        )
        is None
    )
    assert db.execute.await_count == 4


@pytest.mark.parametrize("status", ["complete", "partial", "failed"])
async def test_product_terminal_bootstrap_without_recovery_plan_is_denied(connected, monkeypatch, status):
    asset = await add(connected)
    async with connected.sessions() as db, connected.sessions() as gateway:
        await db.execute(text("UPDATE knowledge_assets SET status=:status WHERE id=:id"), {"status": status, "id": asset.id})
        await db.commit()
        resolver = AsyncMock(return_value={"github_token": "fixture-token"})
        monkeypatch.setattr(control, "prepare_source", resolver)
        with pytest.raises(HTTPException) as denied:
            await control.ingestion_control(
                control.IngestionCommand(
                    callback_grant=connected.messages[-1]["callback_grant"], operation="bootstrap", arguments={"receipt_handle": "fixture"}
                ),
                db,
                gateway,
            )
        assert denied.value.status_code == 403
        resolver.assert_not_awaited()


@pytest.mark.parametrize("busy_status", ["queued", "indexing"])
async def test_busy_source_remains_pending_until_available(product_index_pair, busy_status):
    fixture, first, second, app, request = product_index_pair
    async with fixture.sessions() as db:
        await db.execute(text("UPDATE knowledge_assets SET status=:status,updated_at=NOW() WHERE id=:id"), {"id": first.id, "status": busy_status})
        await db.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        receipt = await client.post(f"/agent-context/products/{A}/index-requests", json=request)
        assert receipt.status_code == 202
        assert (await tick(fixture))["queued"] == 1
        assert fixture.messages[-1]["registry_asset_id"] == second.id
        assert (await tick(fixture))["queued"] == 0
        await finish(fixture, first)
        assert (await tick(fixture))["queued"] == 1
        assert fixture.messages[-1]["registry_asset_id"] == first.id
        assert (await tick(fixture))["queued"] == 0


@pytest.mark.parametrize("recovery", ["retry", "completed", "expired", "failed_operation", "replaced_plan", "configuration_changed"])
async def test_product_terminal_recovery_checks_plan_before_source_access(product_index_pair, monkeypatch, recovery):
    from datetime import timedelta

    fixture, first, second, app, request = product_index_pair
    request["sources"] = request["sources"][:1]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.post(f"/agent-context/products/{A}/index-requests", json=request)
        assert response.status_code == 202
        receipt = response.json()
        assert (await tick(fixture))["queued"] == 1
    resolver = AsyncMock(return_value={"github_token": "fixture-token"})
    monkeypatch.setattr(control, "prepare_source", resolver)
    async with fixture.sessions() as db, fixture.sessions() as gateway:
        await db.execute(text("UPDATE knowledge_assets SET status='failed' WHERE id=:id"), {"id": first.id})
        operation = await gateway.get(ProductOperation, ("org-a", receipt["operation_id"]))
        if recovery == "expired":
            operation.retry_at = utcnow() - timedelta(seconds=1)
        elif recovery == "failed_operation":
            operation.state = "failed"
        elif recovery == "completed":
            operation.state = "succeeded"
            await db.execute(
                text("INSERT INTO index_runs (id,status,started_at) VALUES (CAST(:id AS uuid),'complete',NOW())"), {"id": receipt["run_ids"][BINDING]}
            )
        elif recovery == "replaced_plan":
            await db.execute(
                text(
                    "UPDATE knowledge_assets SET metadata=jsonb_set(metadata,'{context_plan,attempt_id}',to_jsonb(CAST(:attempt AS text))) "
                    "WHERE id=:id"
                ),
                {"id": first.id, "attempt": str(uuid.uuid4())},
            )
        elif recovery == "configuration_changed":
            await db.execute(text("UPDATE product_context_configurations SET revision=2 WHERE product_id=:product"), {"product": A})
        await db.commit()
        await gateway.commit()
        command = control.IngestionCommand(
            callback_grant=fixture.messages[-1]["callback_grant"], operation="bootstrap", arguments={"receipt_handle": "fixture"}
        )
        if recovery in {"retry", "completed"}:
            result = (await control.ingestion_control(command, db, gateway))["result"]
            assert result["context_plan"]["completed"] is (recovery == "completed")
            assert resolver.await_count == (1 if recovery == "retry" else 0)
            assert ("github_token" in result) is (recovery == "retry")
        else:
            with pytest.raises(HTTPException) as denied:
                await control.ingestion_control(command, db, gateway)
            assert denied.value.status_code == 403
            resolver.assert_not_awaited()


async def test_overlapping_requests_schedule_each_source_once(product_index_pair):
    fixture, first, second, app, request = product_index_pair
    request["sources"] = request["sources"][:1]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        original = await client.post(f"/agent-context/products/{A}/index-requests", json=request)
        assert original.status_code == 202
        assert (await tick(fixture))["queued"] == 1
        request["idempotency_key"] = "overlapping-index-request"
        following = await client.post(f"/agent-context/products/{A}/index-requests", json=request)
        assert following.status_code == 202
        assert (await tick(fixture))["queued"] == 0
        await finish(fixture, first)
        assert (await tick(fixture))["queued"] == 1
        assert fixture.messages[-1]["registry_asset_id"] == first.id
        async with fixture.sessions() as db:
            plan = await db.scalar(text("SELECT metadata->'context_plan' FROM knowledge_assets WHERE id=:id"), {"id": first.id})
            assert plan["operation_id"] == following.json()["operation_id"]
        assert (await tick(fixture))["queued"] == 0


@pytest.mark.parametrize("policy", ["enabled", "disabled", "unselected", "not_due"])
@pytest.mark.parametrize("profile_managed", [False, True])
async def test_periodic_refresh_freezes_current_capabilities_and_revision(product_index_pair, monkeypatch, policy, profile_managed):
    fixture, first, second, app, request = product_index_pair
    monkeypatch.setattr(sources, "source_token", AsyncMock(return_value="fixture-token"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        initial = await client.post(f"/agent-context/products/{A}/index-requests", json=request)
        assert initial.status_code == 202
        assert (await tick(fixture))["queued"] == 2
    await finish(fixture, first)
    await finish(fixture, second)
    async with fixture.sessions() as db:
        before = dict((await db.execute(text("SELECT id, ingestion_attempt_id FROM knowledge_assets"))).all())
        if profile_managed:
            await db.execute(text("UPDATE knowledge_assets SET product_source=product_source || jsonb_build_object('profile_managed',true)"))
        await db.execute(
            update(ProductSourceBinding).where(ProductSourceBinding.id.in_([BINDING, OTHER])).values(observed={"source_revision": "b" * 40})
        )
        await db.execute(
            text(
                "UPDATE product_context_configurations SET revision=2,configuration=configuration || CAST(:selection AS jsonb) "
                "WHERE product_id=:product"
            ),
            {
                "product": A,
                "selection": json.dumps(
                    {
                        "capabilities": {"search": False, "structure": True, "documentation": True, "impact": False},
                        "profile_sources": {"enabled": profile_managed},
                        "refresh": {"enabled": policy != "disabled", "interval_minutes": 10080 if policy == "not_due" else 1440},
                        **({"sources": []} if policy == "unselected" else {}),
                    }
                ),
            },
        )
        await db.commit()
    assert (await tick(fixture))["queued"] == (2 if policy == "enabled" else 0)
    if policy != "enabled":
        async with fixture.sessions() as db:
            assert dict((await db.execute(text("SELECT id, ingestion_attempt_id FROM knowledge_assets"))).all()) == before
        return
    async with fixture.sessions() as db, fixture.sessions() as gateway:
        result = await control.ingestion_control(
            control.IngestionCommand(
                callback_grant=fixture.messages[-1]["callback_grant"],
                operation="bootstrap",
                arguments={"receipt_handle": "fixture"},
            ),
            db,
            gateway,
        )
        plan = result["result"]["context_plan"]
        assert plan["operation_id"] != initial.json()["operation_id"]
        assert plan["source_revision"] == "b" * 40
        assert plan["configuration_revision"] == 2
        assert plan["configuration"]["capabilities"] == {"search": False, "structure": True, "documentation": True, "impact": False}
        operation = await gateway.get(ProductOperation, ("org-a", plan["operation_id"]))
        assert operation.receipt["run_ids"][plan["source_id"]] == plan["run_id"]
    assert (await tick(fixture))["queued"] == 0


@pytest.mark.parametrize("source_kind", ["asset", "binding"])
async def test_periodic_refresh_preserves_configured_source_selector(product_index_pair, monkeypatch, source_kind):
    from src.knowledge.capability_configuration import Configuration
    from src.knowledge.capability_routes import validate_sources

    fixture, first, second, app, request = product_index_pair
    source_id = str(first.id) if source_kind == "asset" else BINDING
    configuration = Configuration(sources=[{"kind": source_kind, "id": source_id}], refresh={"enabled": True})
    async with fixture.sessions() as db, fixture.sessions() as gateway:
        await validate_sources(configuration, db, gateway, "org-a", A)
        await db.execute(
            text("UPDATE product_context_configurations SET configuration=CAST(:configuration AS jsonb) WHERE product_id=:product"),
            {"configuration": configuration.model_dump_json(), "product": A},
        )
        await db.commit()
    assert (await tick(fixture))["queued"] == 1
    assert fixture.messages[-1]["registry_asset_id"] == first.id
    monkeypatch.setattr(sources, "source_token", AsyncMock(return_value="fixture-token"))
    async with fixture.sessions() as db, fixture.sessions() as gateway:
        result = await control.ingestion_control(
            control.IngestionCommand(
                callback_grant=fixture.messages[-1]["callback_grant"], operation="bootstrap", arguments={"receipt_handle": "fixture"}
            ),
            db,
            gateway,
        )
        plan = result["result"]["context_plan"]
        assert plan["source_id"] == source_id
        operation = await gateway.get(ProductOperation, ("org-a", plan["operation_id"]))
        assert operation.request["sources"] == [{"source_id": source_id, "binding_generation": 1, "native_revision": "a" * 40}]
        assert set(operation.receipt["run_ids"]) == {source_id}
    assert (await tick(fixture))["queued"] == 0


@pytest.mark.parametrize("changed_revision", ["configuration", "source"])
async def test_periodic_refresh_replaces_obsolete_frozen_request(product_index_pair, changed_revision):
    from src.knowledge.capability_configuration import Configuration

    fixture, first, second, app, request = product_index_pair
    configuration = Configuration(sources=[{"kind": "binding", "id": BINDING}], refresh={"enabled": True})
    async with fixture.sessions() as db, fixture.sessions() as gateway:
        await db.execute(
            text("UPDATE product_context_configurations SET configuration=CAST(:configuration AS jsonb) WHERE product_id=:product"),
            {"configuration": configuration.model_dump_json(), "product": A},
        )
        await db.commit()
        row = (await db.execute(text("SELECT * FROM knowledge_assets WHERE id=:id"), {"id": first.id})).mappings().one()
        assert await refresh.plan_periodic_refresh(db, gateway, row) is True
        assert await refresh.plan_periodic_refresh(db, gateway, row) is True
        original = (await gateway.scalars(select(ProductOperation))).one()
        original_id, original_receipt = original.id, original.receipt
        await gateway.commit()
        if changed_revision == "configuration":
            await db.execute(
                text("""INSERT INTO product_context_configurations
                (tenant_id,product_id,revision,schema_version,configuration,updated_by)
                SELECT tenant_id,product_id,2,schema_version,configuration,updated_by
                FROM product_context_configurations WHERE product_id=:product AND revision=1"""),
                {"product": A},
            )
        else:
            await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(observed={"source_revision": "b" * 40}))
        await db.commit()
        assert await refresh.schedule_index_requests(db, gateway) == 0
        await db.commit()
        assert original.state == "failed"
    initial_messages = len(fixture.messages)
    assert (await tick(fixture))["queued"] == 1
    assert len(fixture.messages) == initial_messages + 1
    assert fixture.messages[-1]["registry_asset_id"] == first.id
    async with fixture.sessions() as db, fixture.sessions() as gateway:
        plan = await db.scalar(text("SELECT metadata->'context_plan' FROM knowledge_assets WHERE id=:id"), {"id": first.id})
        assert plan["operation_id"] != original_id
        assert plan["configuration_revision"] == (2 if changed_revision == "configuration" else 1)
        assert plan["source_revision"] == ("b" * 40 if changed_revision == "source" else "a" * 40)
        operations = (await gateway.scalars(select(ProductOperation))).all()
        assert len(operations) == 2
        assert next(operation.receipt for operation in operations if operation.id == original_id) == original_receipt
    assert (await tick(fixture))["queued"] == 0
    assert len(fixture.messages) == initial_messages + 1


async def test_checkpoint_reuses_prior_attempt_exact_versions_and_dependencies(product_index_pair, monkeypatch):
    import hashlib
    from dataclasses import replace
    from io import BytesIO
    from types import SimpleNamespace

    from src.knowledge import product_storage
    from src.knowledge.ingestion_authority import authorize_ingestion
    from src.knowledge.ingestion_catalog import catalog_command
    from src.knowledge.source_policy.scope import compute_s3_prefix
    from src.knowledge.understanding_corrections import current_item

    fixture, first, second, app, request = product_index_pair
    async with fixture.engine.begin() as db:
        await db.run_sync(lambda conn: migrate(conn, "016_l5_contributions.py"))
        await db.run_sync(lambda conn: migrate(conn, "019_product_understanding.py"))
        await db.execute(
            text(
                "ALTER TABLE index_run_stages ADD COLUMN id uuid PRIMARY KEY DEFAULT gen_random_uuid(), "
                "ADD COLUMN attempts integer, ADD COLUMN verified_at timestamptz"
            )
        )
        await db.execute(
            text("UPDATE product_context_configurations SET configuration=configuration || CAST(:selection AS jsonb)"),
            {
                "selection": json.dumps({"capabilities": {"structure": True, "documentation": True}}),
            },
        )
    request["sources"] = request["sources"][:1]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        assert (await client.post(f"/agent-context/products/{A}/index-requests", json=request)).status_code == 202
        assert (await tick(fixture))["queued"] == 1
    message = next(message for message in reversed(fixture.messages) if message["registry_asset_id"] == first.id)
    async with fixture.sessions() as db:
        authority = await authorize_ingestion(message["callback_grant"], db)
        previous_attempt = str(uuid.uuid4())
        previous_run = str(uuid.uuid5(uuid.UUID(previous_attempt), authority.asset_id))
        structural_id, documentation_id = str(uuid.uuid4()), str(uuid.uuid4())
        prefix = f"{compute_s3_prefix(authority.scope, 'content')}/assets/{first.id}/attempts/{previous_attempt}/"
        artifact = {
            "bucket": "fixture-bucket",
            "object_key": prefix + "structure.json",
            "version_id": "version-1",
            "sha256": hashlib.sha256(b"fixture").hexdigest(),
        }
        for publication, producer, version in ((structural_id, "structure", "scip-v1"), (documentation_id, "documentation", "markdown-v1")):
            await db.execute(
                text("""INSERT INTO understanding_publications
                (id,tenant_id,product_id,asset_id,binding_generation,source_revision,source_hash,producer,producer_version,configuration_revision,attempt_id,state,artifact_manifest)
                VALUES(CAST(:id AS uuid),'org-a',:product,CAST(:asset AS uuid),1,:revision,:hash,:producer,:version,1,
                       CAST(:attempt AS uuid),'current',CAST(:manifest AS jsonb))"""),
                {
                    "id": publication,
                    "product": A,
                    "asset": first.id,
                    "revision": "a" * 40,
                    "hash": "c" * 64,
                    "producer": producer,
                    "version": version,
                    "attempt": previous_attempt,
                    "manifest": json.dumps([artifact]),
                },
            )
        await db.execute(text("INSERT INTO index_runs (id,status,started_at) VALUES (CAST(:run AS uuid),'running',NOW())"), {"run": authority.run_id})
        await db.execute(
            text("""INSERT INTO index_run_stages (run_id,stage,status,artifact_ref,metrics,verified_at)
            VALUES (CAST(:run AS uuid),'deepwiki','verified',:publication,CAST(:metrics AS jsonb),NOW())"""),
            {
                "run": previous_run,
                "publication": "fixture://original-documentation-artifact",
                "metrics": json.dumps({"publication_id": documentation_id, "structure_publication_id": structural_id}),
            },
        )
        storage = SimpleNamespace(bucket="fixture-bucket")
        monkeypatch.setattr(product_storage, "load_storage", AsyncMock(return_value=storage))
        reader = Mock()
        reader.get_object.side_effect = lambda **kwargs: {"VersionId": "version-1", "Body": BytesIO(b"fixture")}
        read_session = Mock(return_value=(reader, {"VersionId": "version-1", "ContentLength": 7}))
        monkeypatch.setattr(product_storage, "read_session", read_session)
        identity = {
            "stage": "scip_structural",
            "producer": "structure",
            "producer_version": "scip-v1",
            "source_revision": "a" * 40,
            "source_hash": "c" * 64,
            "binding_generation": 1,
            "configuration_revision": 1,
            "dependencies": {},
        }
        checkpoint = await catalog_command(db, authority, "checkpoint_stage", identity)
        assert checkpoint == {"publication_id": structural_id, "artifacts": [artifact]}
        assert not authority.permits_object(artifact["object_key"])
        read_session.assert_called_once_with(storage, artifact["object_key"], version="version-1")
        reader.get_object.assert_called_once_with(Bucket="fixture-bucket", Key=artifact["object_key"], VersionId="version-1")
        prose_identity = {
            **identity,
            "stage": "deepwiki",
            "producer": "documentation",
            "producer_version": "markdown-v1",
            "dependencies": {"structure": structural_id},
        }
        prose = await catalog_command(db, authority, "checkpoint_stage", prose_identity)
        assert prose["publication_id"] == documentation_id
        await db.execute(
            text("""INSERT INTO understanding_records
            (publication_id,record_id,kind,record_revision,native_ref,payload,evidence_refs,origin,coverage)
            VALUES(CAST(:publication AS uuid),'retained-item','item',1,'{}','{}','[]','documented','{}')"""),
            {"publication": documentation_id},
        )
        await db.execute(text("UPDATE knowledge_assets SET status='complete' WHERE id=:id"), {"id": first.id})
        assert str((await current_item(db, "org-a", A, "retained-item"))["publication_id"]) == documentation_id
        authority = replace(authority, attempt_id=str(uuid.uuid4()))
        await db.execute(
            text("UPDATE knowledge_assets SET ingestion_attempt_id=CAST(:attempt AS uuid) WHERE id=:id"),
            {"id": first.id, "attempt": authority.attempt_id},
        )
        await db.execute(text("INSERT INTO index_runs (id,status,started_at) VALUES (CAST(:run AS uuid),'running',NOW())"), {"run": authority.run_id})
        assert (await catalog_command(db, authority, "checkpoint_stage", identity))["publication_id"] == structural_id
        assert (await catalog_command(db, authority, "checkpoint_stage", prose_identity))["publication_id"] == documentation_id
        assert str((await current_item(db, "org-a", A, "retained-item"))["publication_id"]) == documentation_id
        assert not authority.permits_object(artifact["object_key"])
        assert await catalog_command(db, authority, "checkpoint_stage", {**prose_identity, "dependencies": {"structure": str(uuid.uuid4())}}) is None
        assert await catalog_command(db, authority, "checkpoint_stage", {**identity, "source_hash": "d" * 64}) is None
        reader.get_object.side_effect = lambda **kwargs: {"VersionId": "version-1", "Body": BytesIO(b"tampered")}
        with pytest.raises(HTTPException) as corrupt:
            await catalog_command(db, authority, "checkpoint_stage", identity)
        assert corrupt.value.status_code == 422
        read_session.reset_mock()
        foreign = {**artifact, "object_key": artifact["object_key"].replace(str(first.id), str(second.id))}
        await db.execute(
            text("UPDATE understanding_publications SET artifact_manifest=CAST(:manifest AS jsonb) WHERE id=CAST(:id AS uuid)"),
            {"id": structural_id, "manifest": json.dumps([foreign])},
        )
        with pytest.raises(HTTPException) as denied:
            await catalog_command(db, authority, "checkpoint_stage", identity)
        assert denied.value.status_code == 403
        read_session.assert_not_called()


@pytest.fixture
async def product_index_pair(connected, monkeypatch):
    r = connected
    async with r.engine.begin() as db:
        await db.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[ProductOnboardingSession.__table__, ProductOperation.__table__]))
        await db.run_sync(lambda conn: migrate(conn, "018_product_context_storage.py"))
        await db.run_sync(lambda conn: migrate(conn, "020_product_context_configuration.py"))
        await db.execute(text("ALTER TABLE index_runs ADD COLUMN error text"))
    first = await add(r, keep_updated=True)
    revision = "a" * 40
    async with r.sessions() as db:
        await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(observed={"source_revision": revision}))
        await db.execute(
            update(ProductSourceBinding)
            .where(ProductSourceBinding.id == OTHER)
            .values(
                project_id="project-a",
                native_id="304",
                observed={"source_revision": revision},
            )
        )
        await db.execute(
            text("""INSERT INTO product_context_configurations
            (tenant_id,product_id,revision,schema_version,configuration,updated_by)
            VALUES ('org-a',:product,1,1,CAST(:config AS jsonb),'owner')"""),
            {
                "product": A,
                "config": json.dumps(
                    {
                        "sources": [{"kind": "binding", "id": BINDING}, {"kind": "binding", "id": OTHER}],
                    }
                ),
            },
        )
        await db.commit()
    monkeypatch.setattr(
        sources,
        "describe_source",
        AsyncMock(
            return_value={
                "name": "fixture/second",
                "source_ref": "https://github.com/fixture/second",
                "connection_name": "fixture",
                "app_id": "505",
            }
        ),
    )
    async with r.sessions() as db, r.sessions() as gateway:
        second = await routes.register_asset(
            AssetCreateRequest(
                asset_type="repo",
                source_ref="https://github.com/fixture/second",
                scope="product",
                product_id=A,
                source_binding_id=OTHER,
                keep_updated=True,
            ),
            db,
            gateway,
            actor(),
        )
    await finish(r, first)
    await finish(r, second)
    app = FastAPI()
    app.include_router(routes._router)

    async def session():
        async with r.sessions() as db:
            yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_agent_context_db] = session
    app.dependency_overrides[get_current_user] = actor
    request = {
        "project_id": "project-a",
        "profile_revision": "1",
        "configuration_revision": 1,
        "sources": [{"source_id": source_id, "binding_generation": 1, "native_revision": revision} for source_id in (BINDING, OTHER)],
        "idempotency_key": "unique-index-request-authority",
    }
    return r, first, second, app, request


@pytest.mark.parametrize("change", ["disabled", "revoked", "removed"])
async def test_disabled_or_revoked_source_does_not_block_eligible_index_work(product_index_pair, change):
    r, first, second, app, request = product_index_pair
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        accepted = await client.post(f"/agent-context/products/{A}/index-requests", json=request)
        assert accepted.status_code == 202, accepted.text
        receipt = accepted.json()
        if change == "disabled":
            async with r.sessions() as db, r.sessions() as gateway:
                assert await api.update_refresh(first.id, api.RefreshSettings(enabled=False, revision=1), db, gateway, actor()) == {
                    "enabled": False,
                    "revision": 2,
                }
        elif change == "revoked":
            async with r.sessions() as db:
                await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(status="revoked"))
                await db.commit()
        else:
            async with r.sessions() as db, r.sessions() as gateway:
                await routes.delete_asset(first.id, db, gateway, actor())
        prior = len(r.messages)
        result = await tick(r)
        assert result["queued"] == 1
        assert len(r.messages) == prior + 1 and r.messages[-1]["registry_asset_id"] == second.id
        status = (await client.get(receipt["status_url"])).json()
        assert status["state"] == "partial"
        assert status["source_states"] == {BINDING: "incomplete", OTHER: "queued"}
        async with r.sessions() as db:
            failed = await db.execute(
                text("SELECT status,error FROM index_runs WHERE id=CAST(:run AS uuid)"),
                {
                    "run": receipt["run_ids"][BINDING],
                },
            )
            assert failed.one().status == "incomplete"
        assert (await tick(r))["queued"] == 0
        assert len(r.messages) == prior + 1


async def test_removed_source_revokes_reads_and_disconnected_import_keeps_membership_reads(connected):
    r = connected
    asset = await add(r, keep_updated=True)
    await finish(r, asset)
    async with r.sessions() as db:
        await db.execute(update(ChannelTenantMap).where(ChannelTenantMap.id == "connection-a").values(ownership_disputed=True))
        await db.commit()
    assert (await tick(r))["blocked"] == 1
    async with r.sessions() as db, r.sessions() as gateway:
        detail = await routes.get_asset_detail(asset.id, db, gateway, actor("peer"))
        assert detail.id == asset.id and detail.status == "complete"
        assert (await listing(r, "peer"))["items"][0]["asset_id"] == asset.id
        await db.execute(
            update(ProductSourceBinding)
            .where(ProductSourceBinding.id == BINDING)
            .values(
                status="unlinked",
                unlinked_at=utcnow(),
            )
        )
        await db.commit()
        assert (await routes.get_asset_detail(asset.id, db, gateway, actor("peer"))).status == "complete"
        await db.execute(delete(TeamMembership).where(TeamMembership.user_id == "peer"))
        await db.commit()
    async with r.sessions() as db, r.sessions() as gateway:
        with pytest.raises(HTTPException) as denied:
            await routes.get_asset_detail(asset.id, db, gateway, actor("peer"))
        assert denied.value.status_code == 404
        await routes.delete_asset(asset.id, db, gateway, actor())
        with pytest.raises(HTTPException) as removed:
            await routes.get_asset_detail(asset.id, db, gateway, actor())
        assert removed.value.status_code == 404
        assert all(item.get("asset_id") != asset.id for item in (await listing(r))["items"])


async def test_one_revoked_source_does_not_block_other_product_refreshes(connected, monkeypatch):
    r = connected
    first = await add(r, keep_updated=True)
    async with r.sessions() as db:
        await db.execute(update(ProductProjectBinding).where(ProductProjectBinding.project_id == "project-b").values(product_id=A))
        await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == OTHER).values(native_id="304"))
        await db.commit()
    monkeypatch.setattr(
        sources,
        "describe_source",
        AsyncMock(
            return_value={
                "name": "fixture/second",
                "source_ref": "https://github.com/fixture/second",
                "connection_name": "fixture",
                "app_id": "505",
            }
        ),
    )
    async with r.sessions() as db, r.sessions() as gateway:
        second = await routes.register_asset(
            AssetCreateRequest(
                asset_type="repo",
                source_ref="https://github.com/fixture/second",
                scope="product",
                product_id=A,
                source_binding_id=OTHER,
                keep_updated=True,
            ),
            db,
            gateway,
            actor(),
        )
    await finish(r, first)
    await finish(r, second)
    async with r.sessions() as db:
        await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(status="revoked"))
        await db.commit()
    assert await tick(r) == {"queued": 1, "blocked": 1, "after": None}
    assert r.messages[-1]["source"] == "fixture/second"


async def test_source_migration_is_required_before_new_routes_are_available(registry):  # noqa: F811
    r = registry
    await r.upgrade()
    with pytest.raises(HTTPException) as error:
        await listing(r)
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "knowledge_source_setup_required"


@pytest.mark.parametrize("profile_managed", [False, True])
async def test_changed_binding_can_be_explicitly_reconnected_without_losing_knowledge(connected, profile_managed):
    r = connected
    if profile_managed:
        async with r.engine.begin() as db:
            await db.run_sync(lambda conn: migrate(conn, "020_product_context_configuration.py"))
        async with r.sessions() as db:
            await db.execute(
                text("""INSERT INTO product_context_configurations
                (tenant_id,product_id,revision,schema_version,configuration,updated_by)
                VALUES ('org-a',:product,1,1,CAST(:configuration AS jsonb),'member')"""),
                {"product": A, "configuration": json.dumps({"profile_sources": {"enabled": True}})},
            )
            await db.commit()
    asset = await add(r, keep_updated=True, profile_managed=profile_managed)
    await finish(r, asset)
    async with r.sessions() as db:
        await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(generation=2))
        await db.commit()
    before = (await listing(r))["items"][0]
    assert before["eligible"] is False and before["needs_reconnect"] is True
    assert (await tick(r))["blocked"] == 1
    reconnected = await add(r, keep_updated=True)
    assert reconnected.id == asset.id
    current = (await listing(r))["items"][0]
    assert current["eligible"] is True and current["revision"] == 2
    assert current["profile_managed"] is profile_managed
    assert (await tick(r))["queued"] == 1


async def test_repository_rename_reconnects_the_same_asset(connected, monkeypatch):
    r = connected
    asset = await add(r, keep_updated=True)
    await finish(r, asset)
    description = AsyncMock(
        return_value={
            "name": "fixture/renamed",
            "source_ref": "https://github.com/fixture/renamed",
            "connection_name": "fixture",
            "app_id": "505",
        }
    )
    monkeypatch.setattr(sources, "describe_source", description)
    monkeypatch.setattr(api, "describe_source", description)
    entry = (await listing(r))["items"][0]
    assert entry["needs_reconnect"] is True and entry["source_ref"] == "https://github.com/fixture/renamed"
    async with r.sessions() as db, r.sessions() as gateway:
        result = await api.include_source(A, BINDING, api.IncludeSource(source_ref=entry["source_ref"], keep_updated=True), db, gateway, actor())
        assert result.id == asset.id and result.source_ref == entry["source_ref"]
        assert await db.scalar(text("SELECT COUNT(*) FROM knowledge_assets")) == 1


async def test_source_index_button_pins_current_scope_and_replays_receipt(product_index_pair):
    r, first, second, app, request = product_index_pair
    body = {"asset_id": first.id, "expected_configuration_revision": request["configuration_revision"], "idempotency_key": "source-button-request-1"}
    url = f"/agent-context/products/{A}/index-requests/from-source"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        accepted = await client.post(url, json=body)
        assert accepted.status_code == 202, accepted.text
        receipt = accepted.json()
        assert receipt["sources"] == [request["sources"][0]]
        assert receipt["project_id"] == request["project_id"]
        assert receipt["configuration_revision"] == request["configuration_revision"]
        assert (await client.post(url, json=body)).json() == receipt
        assert (await client.post(url, json={**body, "asset_id": second.id})).status_code == 409
        assert (await tick(r))["queued"] == 1
        assert r.messages[-1]["registry_asset_id"] == first.id
        async with r.sessions() as db:
            plan = await db.scalar(text("SELECT metadata->'context_plan' FROM knowledge_assets WHERE id=:id"), {"id": first.id})
            assert plan["operation_id"] == receipt["operation_id"]
            assert plan["source_id"] == BINDING
        assert (await tick(r))["queued"] == 0


@pytest.mark.parametrize("change", ["configuration", "foreign_product", "disabled", "revoked", "unselected", "missing_revision"])
async def test_source_index_button_rejects_changed_authority(product_index_pair, change):
    r, first, second, app, request = product_index_pair
    body = {"asset_id": first.id, "expected_configuration_revision": request["configuration_revision"], "idempotency_key": "source-button-request-2"}
    product = B if change == "foreign_product" else A
    async with r.sessions() as db:
        if change == "configuration":
            body["expected_configuration_revision"] += 1
        elif change == "disabled":
            await db.execute(text("UPDATE knowledge_assets SET refresh_enabled=false WHERE id=:id"), {"id": first.id})
        elif change == "revoked":
            await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(status="revoked"))
        elif change == "unselected":
            await db.execute(
                text("UPDATE product_context_configurations SET configuration=jsonb_set(configuration,'{sources}','[]') WHERE product_id=:product"),
                {"product": A},
            )
        elif change == "missing_revision":
            await db.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == BINDING).values(observed={}))
        await db.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        result = await client.post(f"/agent-context/products/{product}/index-requests/from-source", json=body)
        assert result.status_code == (404 if change == "foreign_product" else 409), result.text
    async with r.sessions() as db:
        assert (await db.scalars(select(ProductOperation))).all() == []
