"""Authorization readers share the gate; revocation remains exclusive."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.internal.connector_context_routes import _lock_module
from src.products.models import ConnectorModuleAdmission
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401


@pytest.mark.asyncio
async def test_parallel_module_reads_still_serialize_with_revocation(pg_url):  # noqa: F811 -- imported pytest fixture
    engine = create_async_engine(to_async_url(pg_url))
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE organizations (id varchar(255) PRIMARY KEY)"))
            await connection.run_sync(ConnectorModuleAdmission.__table__.create)
            await connection.execute(text("INSERT INTO organizations VALUES ('tenant')"))
            await connection.execute(text("INSERT INTO connector_module_admissions VALUES ('tenant', 1, true, now())"))
        sessions = async_sessionmaker(engine)
        async with sessions() as first, sessions() as second, sessions() as writer:
            async with first.begin(), second.begin():
                assert (await _lock_module(first, "tenant", shared=True)).enabled
                await second.execute(text("SET LOCAL lock_timeout = '100ms'"))
                assert (await _lock_module(second, "tenant", shared=True)).enabled
                with pytest.raises(DBAPIError) as blocked:
                    async with writer.begin():
                        await writer.execute(text("SET LOCAL lock_timeout = '100ms'"))
                        await _lock_module(writer, "tenant")
                assert blocked.value.orig.sqlstate == "55P03"
            async with writer.begin():
                admission = await _lock_module(writer, "tenant")
                admission.enabled = False
                admission.generation += 1
                await writer.flush()
                with pytest.raises(DBAPIError) as blocked:
                    async with first.begin():
                        await first.execute(text("SET LOCAL lock_timeout = '100ms'"))
                        await _lock_module(first, "tenant", shared=True)
                assert blocked.value.orig.sqlstate == "55P03"
            async with first.begin():
                revoked = await _lock_module(first, "tenant", shared=True)
                assert not revoked.enabled and revoked.generation == 2
    finally:
        await engine.dispose()
