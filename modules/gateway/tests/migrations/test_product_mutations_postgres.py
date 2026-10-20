"""Product mutations commit receipts and their dependent journal rows together."""

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.auth.dependencies import get_current_user
from src.products.models import Product, ProductChange, ProductOperation, ProductProjectBinding, Project
from src.products.routes import router
from src.shared.database import get_db
from src.shared.models.organization import Organization, User
from tests.migrations.conftest_postgres import to_async_url, upgrade


@pytest.mark.parametrize("operation_name", ["bindProject", "unbindProject", "updateProject"])
async def test_product_mutation_commits_receipt_and_journal(pg_url, valid_token_context, monkeypatch, operation_name):
    upgrade(pg_url, "113_product_scope_guard")
    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "true")
    monkeypatch.setattr("src.products.routes.utcnow", lambda: datetime(2026, 2, 2, tzinfo=UTC))
    engine = create_async_engine(to_async_url(pg_url))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    actor = valid_token_context
    product_id = "receipt-order-product"
    configuration = {"governance": {"criticality": "low"}}
    try:
        async with sessions() as session:
            session.add(Organization(id=actor.org_id, name="Receipt fixture"))
            await session.flush()
            session.add(User(id=actor.user_id, org_id=actor.org_id, team_id=actor.team_id, email="owner@example.test", user_kind="human"))
            session.add(
                Product(
                    tenant_id=actor.org_id,
                    id=product_id,
                    name="Planner",
                    purpose="Verify receipts",
                    intended_users=["Maintainers"],
                    owner_user_id=actor.user_id,
                    created_by=actor.user_id,
                    starting_point="idea",
                )
            )
            session.add_all(
                [
                    Project(tenant_id=actor.org_id, id=project_id, name=project_id, owner_user_id=actor.user_id, configuration=configuration)
                    for project_id in ("first-scope", "second-scope", "unbound-scope")
                ]
            )
            await session.flush()
            session.add_all(
                [
                    ProductProjectBinding(
                        tenant_id=actor.org_id,
                        product_id=product_id,
                        project_id=project_id,
                        valid_from=datetime(2026, 2, 1, tzinfo=UTC),
                        provenance={"source": "test"},
                    )
                    for project_id in ("first-scope", "second-scope")
                ]
            )
            await session.commit()

        async def database():
            async with sessions() as session:
                yield session

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = database
        app.dependency_overrides[get_current_user] = lambda: actor
        path = f"/v1/products/{product_id}/projects"
        project_id = "unbound-scope" if operation_name == "bindProject" else "second-scope"
        request_headers = {"Idempotency-Key": f"postgres_receipt_{operation_name}", "If-Profile-Revision": "1"}
        if operation_name == "bindProject":
            method, url, body = "POST", path, {"project_id": project_id}
        elif operation_name == "unbindProject":
            method, url, body = "DELETE", f"{path}/{project_id}", None
        else:
            method, url, body = "PATCH", f"{path}/{project_id}/configuration", {"name": "Updated", "configuration": {"basic": {}}}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            result = await client.request(method, url, json=body, headers=request_headers)
            assert result.status_code == 200, result.text
            assert result.json()["revision"] == 2
            replay = await client.request(method, url, json=body, headers=request_headers)
            assert replay.status_code == 200 and replay.json() == result.json()

        async with sessions() as readback:
            operation = (await readback.scalars(select(ProductOperation))).one()
            change = (await readback.scalars(select(ProductChange))).one()
            product = await readback.get(Product, (actor.org_id, product_id))
            project = await readback.get(Project, (actor.org_id, project_id))
            bindings = (await readback.scalars(select(ProductProjectBinding).where(ProductProjectBinding.valid_to.is_(None)))).all()
            assert product.revision == change.revision == operation.receipt["revision"] == 2
            assert operation.operation == operation_name
            assert operation.actor_id == change.actor_id == actor.user_id
            assert change.operation_id == operation.id
            assert change.snapshot == operation.receipt["profile"] == result.json()
            assert operation.project_id == change.project_id == project_id
            expected_count = {"bindProject": 3, "unbindProject": 1, "updateProject": 2}[operation_name]
            assert len(bindings) == expected_count
            if operation_name == "updateProject":
                assert project.name == "Updated" and project.configuration == {"basic": {}}
                assert change.changed_paths == ["/project/name", "/project/configuration"]
            else:
                assert project.configuration == configuration
                version = change.relationship_versions[0]
                assert version["project_id"] == project_id
                assert ("valid_to" in version) == (operation_name == "unbindProject")
    finally:
        await engine.dispose()
