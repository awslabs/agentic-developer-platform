from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.agentauth.chat_answer_evidence import ProductAnswerEvidence
from src.agentauth.chat_product_release import _combine_answers
from src.knowledge import architecture_views as views
from src.knowledge import product_explain
from src.products.models import Product, ProductArchitectureView

PRODUCT = "10000000-0000-4000-8000-000000000001"
SOURCE = "20000000-0000-4000-8000-000000000001"
VIEW = UUID("30000000-0000-4000-8000-000000000001")


@pytest.fixture
async def database(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(lambda conn: Product.__table__.create(conn))
        await connection.run_sync(lambda conn: ProductArchitectureView.__table__.create(conn))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add(
            Product(
                tenant_id="tenant",
                id=PRODUCT,
                name="Learning",
                purpose="Education",
                intended_users=[],
                owner_user_id="owner",
                starting_point="new",
                created_by="owner",
            )
        )
        await db.commit()
        monkeypatch.setattr(views, "require_product_access", AsyncMock(return_value=SimpleNamespace(member_id="owner")))
        monkeypatch.setattr(
            views,
            "read_product_map",
            AsyncMock(
                return_value={
                    "groups": [{"source_id": SOURCE}],
                    "components": [{"source_id": SOURCE}],
                }
            ),
        )
        yield db
    await engine.dispose()


@pytest.mark.asyncio
async def test_save_is_durable_scoped_and_idempotent(database):
    actor = SimpleNamespace(org_id="tenant")
    body = views.SaveView(name="Overview", source_ids=[SOURCE])
    response = Response()
    first = await views.save_view(PRODUCT, VIEW, body, response, database, object(), actor)
    second = await views.save_view(PRODUCT, VIEW, body, Response(), database, object(), actor)
    assert first == second and response.headers["Cache-Control"] == "no-store"
    assert first["source_ids"] == [SOURCE]
    assert not {"components", "edges", "evidence_refs"}.intersection(first)
    assert len((await views.list_views(PRODUCT, Response(), database, actor))["items"]) == 1
    assert (await views.list_views(PRODUCT, Response(), database, SimpleNamespace(org_id="other")))["items"] == []
    with pytest.raises(HTTPException) as conflict:
        await views.save_view(PRODUCT, VIEW, views.SaveView(name="Changed", source_ids=[SOURCE]), Response(), database, object(), actor)
    assert conflict.value.status_code == 409
    await views.delete_view(PRODUCT, VIEW, database, actor)
    assert (await views.list_views(PRODUCT, Response(), database, actor))["items"] == []


@pytest.mark.asyncio
async def test_save_rejects_unavailable_source_without_writing(database):
    views.read_product_map.return_value = {"groups": [], "components": []}
    with pytest.raises(HTTPException) as refused:
        await views.save_view(
            PRODUCT, VIEW, views.SaveView(name="Overview", source_ids=[SOURCE]), Response(), database, object(), SimpleNamespace(org_id="tenant")
        )
    assert refused.value.status_code == 409
    assert await database.get(ProductArchitectureView, ("tenant", PRODUCT, str(VIEW))) is None


@pytest.mark.asyncio
async def test_revoked_product_access_stops_all_view_operations(database):
    views.require_product_access.side_effect = HTTPException(404, "Product not found")
    actor = SimpleNamespace(org_id="tenant")
    for operation in (
        lambda: views.list_views(PRODUCT, Response(), database, actor),
        lambda: views.save_view(PRODUCT, VIEW, views.SaveView(name="Overview", source_ids=[SOURCE]), Response(), database, object(), actor),
        lambda: views.delete_view(PRODUCT, VIEW, database, actor),
    ):
        with pytest.raises(HTTPException) as refused:
            await operation()
        assert refused.value.status_code == 404
    views.read_product_map.assert_not_awaited()


@pytest.mark.parametrize("sources", [[SOURCE, SOURCE], ["../other-product"], []])
def test_save_rejects_invalid_source_selection(sources):
    with pytest.raises(ValidationError):
        views.SaveView(name="Overview", source_ids=sources)


@pytest.mark.asyncio
async def test_chat_view_does_not_require_search_or_claim_a_completed_index(monkeypatch):
    authorize = AsyncMock()
    monkeypatch.setattr(product_explain, "require_product_access", authorize)
    search = AsyncMock(side_effect=AssertionError("Architecture opening must not dispatch billed search"))
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    receipt = AsyncMock()
    result = await product_explain.assemble_answer(
        product_explain.ExplainRequest(question="Show architecture", view="architecture", source_filters=[SOURCE]),
        object(),
        object(),
        object(),
        PRODUCT,
        object(),
        before_release=receipt,
    )
    answer = ProductAnswerEvidence.model_validate(result)
    assert answer.architecture_view.product_id == PRODUCT
    assert answer.architecture_view.source_ids == [SOURCE]
    assert answer.sections[0].claims == []
    assert answer.coverage.status == "partial"
    receipt.assert_awaited_once()
    search.assert_not_awaited()
    # The reference survives durable session provenance combination.
    retained = _combine_answers(answer, answer)
    assert retained.architecture_view == answer.architecture_view
    await product_explain.verify_answer_current(retained, object(), object(), object(), PRODUCT)
    with pytest.raises(HTTPException) as refused:
        await product_explain.verify_answer_current(retained, object(), object(), object(), "other-product")
    assert refused.value.status_code == 404
    authorize.side_effect = HTTPException(404, "Product not found")
    with pytest.raises(HTTPException):
        await product_explain.verify_answer_current(retained, object(), object(), object(), PRODUCT)


def test_view_migration_matches_model_and_can_be_reversed():
    import runpy
    from pathlib import Path

    from sqlalchemy import create_engine, inspect

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = runpy.run_path(str(Path(__file__).resolve().parents[2] / "alembic/versions/205_product_architecture_views.py"))
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        Product.__table__.create(connection)
        with Operations.context(MigrationContext.configure(connection)):
            migration["upgrade"]()
            inspector = inspect(connection)
            assert {column["name"] for column in inspector.get_columns("product_architecture_views")} == set(
                ProductArchitectureView.__table__.columns.keys()
            )
            assert inspector.get_pk_constraint("product_architecture_views")["constrained_columns"] == ["tenant_id", "product_id", "id"]
            migration["downgrade"]()
            assert "product_architecture_views" not in inspect(connection).get_table_names()
    engine.dispose()
