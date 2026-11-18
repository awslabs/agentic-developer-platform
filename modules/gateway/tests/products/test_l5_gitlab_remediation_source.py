"""A managed GitLab scan resolves only its current Product source/registration."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_gitlab_remediation_source as gitlab
from src.l5_security_remediation import source_repository
from src.products.models import ProductSourceBinding


@pytest.mark.parametrize("change", [None, "tenant", "project", "connection", "revoked", "unlinked"])
async def test_gitlab_scan_source_query_preserves_scope_fences(monkeypatch, change):
    from src.products import routes

    actor = SimpleNamespace(org_id="tenant", user_id="owner", account_type="human")
    source = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "product",
        "record_type": "repository_commit",
        "record_id": "8",
        "record_revision": "a" * 40,
    }
    run = SimpleNamespace(product_id="product", project_id="project", input={"sources": [source]})
    row = ProductSourceBinding(
        id="source",
        tenant_id="tenant",
        project_id="project",
        kind="repository",
        provider="gitlab",
        managed_gitlab_product_id="product",
        native_id="8",
        namespace="44",
        status="healthy",
        generation=1,
        revision=1,
        desired={"source_revision": "a" * 40},
    )
    if change in {"tenant", "project"}:
        setattr(row, change + "_id", "other")
    elif change == "connection":
        row.managed_gitlab_product_id = "other"
    elif change == "revoked":
        row.status = "revoked"
    elif change == "unlinked":
        row.status = "unlinked"
        row.unlinked_at = datetime.now(UTC)
    monkeypatch.setattr(routes, "scoped_product", AsyncMock())
    reader = AsyncMock(return_value={"provider": "gitlab", "repository_id": "8"})
    monkeypatch.setattr(gitlab, "repository", reader)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(ProductSourceBinding.__table__.create)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            db.add(row)
            await db.commit()
            if change:
                with pytest.raises(HTTPException) as error:
                    await source_repository(db, actor, run)
                assert error.value.status_code == 404
                reader.assert_not_awaited()
            else:
                assert await source_repository(db, actor, run) == {"provider": "gitlab", "repository_id": "8"}
                reader.assert_awaited_once_with(db, actor, run, row, lock=True)
    finally:
        await engine.dispose()
