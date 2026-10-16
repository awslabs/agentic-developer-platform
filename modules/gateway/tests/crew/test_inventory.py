"""Registration fixtures use independent database connections for concurrent callers."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.crew.inventory import CrewExecutorInventory
from src.shared.models.crew_executor import CrewExecutor, CrewOwnerGeneration
from src.shared.models.dev_box import DevBox


@pytest.fixture
async def inventory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'crew.sqlite'}", connect_args={"timeout": 10})
    async with engine.begin() as connection:
        await connection.run_sync(CrewExecutor.__table__.create)
        await connection.run_sync(CrewOwnerGeneration.__table__.create)
        await connection.run_sync(DevBox.__table__.create)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield CrewExecutorInventory(factory), factory
    finally:
        await engine.dispose()


async def test_concurrent_ensure_has_one_live_owner_and_generation(inventory):
    repository, factory = inventory
    rows = await asyncio.gather(*(repository.ensure(tenant_id="tenant-a", user_id="user-a") for _ in range(8)))
    assert {row.id for row in rows} == {rows[0].id}
    assert {row.generation for row in rows} == {1}
    assert len(rows[0].owner_key) == 52
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(CrewExecutor)) == 1


async def test_partial_index_rejects_second_live_row_but_separates_tenants(inventory):
    repository, factory = inventory
    first, other_tenant = await asyncio.gather(
        repository.ensure(tenant_id="tenant-a", user_id="shared-user"),
        repository.ensure(tenant_id="tenant-b", user_id="shared-user"),
    )
    assert first.id != other_tenant.id
    async with factory.begin() as session:
        await session.execute(update(CrewExecutor).where(CrewExecutor.id == first.id).values(state="deleted"))
    replacement = await repository.ensure(tenant_id="tenant-a", user_id="shared-user")
    assert replacement.id != first.id and replacement.generation == first.generation + 1
    assert replacement.owner_key != first.owner_key
    assert other_tenant.owner_key != first.owner_key
    assert (await repository.ensure(tenant_id="tenant-b", user_id="shared-user")).id == other_tenant.id


async def test_replacement_generation_inherits_only_its_owners_selected_checkpoint(inventory):
    repository, factory = inventory
    first = await repository.ensure(tenant_id="tenant-a", user_id="shared-user")
    other = await repository.ensure(tenant_id="tenant-b", user_id="shared-user")
    async with factory.begin() as session:
        await session.execute(
            update(CrewExecutor).where(CrewExecutor.id == first.id).values(state="deleted", latest_verified_checkpoint_id="checkpoint-v1")
        )
        await session.execute(update(CrewExecutor).where(CrewExecutor.id == other.id).values(latest_verified_checkpoint_id="foreign-checkpoint"))
    replacement = await repository.ensure(tenant_id="tenant-a", user_id="shared-user")
    assert replacement.generation == first.generation + 1
    assert replacement.latest_verified_checkpoint_id == "checkpoint-v1"
    assert replacement.owner_key != first.owner_key
    async with factory.begin() as session:
        await session.execute(update(CrewExecutor).where(CrewExecutor.id == replacement.id).values(state="deleted"))
    third = await repository.ensure(tenant_id="tenant-a", user_id="shared-user")
    assert third.generation == first.generation + 2
    assert third.latest_verified_checkpoint_id == "checkpoint-v1"
    assert (await repository.ensure(tenant_id="tenant-b", user_id="shared-user")).id == other.id


async def test_registration_requires_both_owner_parts(inventory):
    repository, _ = inventory
    with pytest.raises(ValueError, match="tenant and user"):
        await repository.ensure(tenant_id="", user_id="user-a")


async def test_postgres_owner_lock_uses_a_bindable_integer_not_text():
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.begin = MagicMock()
    session.begin.return_value.__aenter__.return_value = session
    session.bind.dialect.name = "postgresql"
    executor = CrewExecutor(id="example", tenant_id="tenant-a", user_id="user-a", generation=1)
    cursor = CrewOwnerGeneration(tenant_id="tenant-a", user_id="user-a", generation=0)
    session.scalar.side_effect = [cursor, None, None, None, None, executor]
    factory = MagicMock(return_value=session)
    assert await CrewExecutorInventory(factory).ensure(tenant_id="tenant-a", user_id="user-a") is executor
    lock_statement = session.execute.call_args_list[0].args[0]
    values = lock_statement.compile(dialect=postgresql.dialect()).params.values()
    assert len(tuple(values)) == 1
    assert all(isinstance(value, int) and not isinstance(value, bool) for value in values)
    cursor_statement = session.execute.call_args_list[1].args[0]
    assert "ON CONFLICT (tenant_id, user_id) DO NOTHING" in str(cursor_statement.compile(dialect=postgresql.dialect()))
    insert_statement = session.execute.call_args_list[2].args[0]
    compiled = insert_statement.compile(dialect=postgresql.dialect())
    assert "ON CONFLICT (tenant_id, user_id) WHERE state <> 'deleted' DO NOTHING" in str(compiled)
    assert "state_1" not in compiled.params
