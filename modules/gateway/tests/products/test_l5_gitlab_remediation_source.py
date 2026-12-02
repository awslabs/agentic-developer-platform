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


@pytest.mark.parametrize("change", [None, "inactive", "tenant", "product", "project", "native", "repo", "instance"])
async def test_only_matching_active_registration_is_retryable_unavailability(monkeypatch, change):
    connection = gitlab.ManagedGitlabConnection("product", "tenant", "https://gitlab.example.test", 1, "group", "digest", "owner", 7)
    actor = SimpleNamespace(org_id="tenant")
    run = SimpleNamespace(product_id="product", project_id="project")
    registration = gitlab.RootBinding(
        source="gitlab",
        producer_role="arn:aws:iam::123456789012:role/producer",
        tenant_id="tenant",
        product_id="product",
        adp_project_id="project",
        project_id=8,
        repo="group/repo",
        instance=connection.instance_url,
        managed=True,
        personas={"agent-codex-developer"},
    )
    changes = {
        "tenant": {"tenant_id": "other"},
        "product": {"product_id": "other"},
        "project": {"adp_project_id": "other"},
        "native": {"project_id": 9},
        "repo": {"repo": "group/other"},
        "instance": {"instance": "https://other.example.test"},
    }
    registration = registration.model_copy(update=changes.get(change, {}))
    monkeypatch.setattr(gitlab, "connection_access", AsyncMock(return_value=connection))
    monkeypatch.setattr(gitlab, "read", AsyncMock(return_value=({"path_with_namespace": "group/repo"}, None)))
    monkeypatch.setattr(gitlab, "root_bindings", lambda: [])
    monkeypatch.setattr(
        gitlab, "read_rows", lambda **kw: [{"active": change != "inactive", "lease_until": 0, "binding": registration.model_dump_json()}]
    )
    authorize = AsyncMock()
    monkeypatch.setattr(gitlab, "resolve_connection", authorize)
    with pytest.raises(HTTPException) as error:
        await gitlab.repository(None, actor, run, SimpleNamespace(native_id="8"))
    assert error.value.status_code == (503 if change is None else 409)
    authorize.assert_not_awaited()
