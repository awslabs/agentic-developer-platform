"""Product UUIDs resolve through current canonical GitHub installation ownership."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.l5_security_remediation import source_repository
from src.products.models import ProductSourceBinding

CONNECTION = "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize(
    "change",
    [
        None,
        "foreign_project",
        "foreign_tenant",
        "wrong_connection",
        "unlinked",
        "revoked",
        "owner_denied",
        "connection_denied",
        "provider_repo",
        "provider_namespace",
    ],
)
async def test_canonical_connection_and_repository_fences(monkeypatch, change):
    monkeypatch.setenv(
        "BG_TOKEN_SECRET_KEY", "test-secret-key-do-not-use-in-production"
    )
    from src.products import routes, source_routes

    source = dict(
        tenant_id="tenant",
        project_id="project",
        source_connection_id=CONNECTION,
        record_type="repository_commit",
        record_id="123456",
        record_revision="a" * 40,
    )
    run = SimpleNamespace(
        input={"sources": [source]}, product_id="product", project_id="project"
    )
    actor = SimpleNamespace(org_id="tenant", user_id="owner", account_type="human")
    row = ProductSourceBinding(
        tenant_id="tenant",
        id="binding",
        project_id="project",
        kind="repository",
        provider="github",
        installation_id=CONNECTION,
        namespace="234567",
        native_id="123456",
        status="degraded",
        desired={"source_revision": "b" * 40},
        generation=1,
        revision=1,
    )
    if change == "foreign_project":
        row.project_id = "other"
    if change == "foreign_tenant":
        row.tenant_id = "other"
    if change == "wrong_connection":
        row.installation_id = "other"
    if change == "unlinked":
        row.status = "unlinked"
        row.unlinked_at = datetime.now(UTC)
    if change == "revoked":
        row.status = "revoked"
    calls = []

    async def scoped(db, current_actor, product_id, project_id):
        assert current_actor is actor and (product_id, project_id) == (
            "product",
            "project",
        )
        if change == "owner_denied":
            raise HTTPException(404)

    async def connection(db, current_actor, binding, *, lock, refresh):
        assert (
            current_actor is actor
            and binding.installation_id == CONNECTION
            and lock is True
            and refresh is True
        )
        calls.append("connection")
        if change == "connection_denied":
            return None
        return SimpleNamespace(
            id=CONNECTION,
            org_id="tenant",
            provider="github",
            ownership_disputed=False,
            installation_id="345678",
            provider_scope_id="234567",
        )

    monkeypatch.setattr(routes, "scoped_product", scoped)
    monkeypatch.setattr(source_routes, "connection_access", connection)

    async def repository(installation_id, repository_id):
        assert (installation_id, repository_id) == (345678, 123456)
        calls.append("provider")
        return {
            "id": 123456 if change != "provider_repo" else 42,
            "full_name": "example/repo",
            "owner": {
                "id": 234567 if change != "provider_namespace" else 42,
                "login": "example",
            },
        }

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(ProductSourceBinding.__table__.create)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            db.add(row)
            await db.commit()
            if change:
                with pytest.raises(HTTPException) as error:
                    await source_repository(
                        db,
                        actor,
                        run,
                        github_client=SimpleNamespace(
                            get_installation_repository=repository
                        ),
                    )
                assert error.value.status_code == 404
                if change not in {"provider_repo", "provider_namespace"}:
                    assert "provider" not in calls
            else:
                identity = await source_repository(
                    db,
                    actor,
                    run,
                    github_client=SimpleNamespace(
                        get_installation_repository=repository
                    ),
                )
                assert identity == {
                    "provider": "github",
                    "connection_id": "installation:345678",
                    "repository_id": "123456",
                    "repository": "example/repo",
                }
                assert calls == ["connection", "provider"]
    finally:
        await engine.dispose()
