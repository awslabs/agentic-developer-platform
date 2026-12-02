"""Schema and migration tests for platform-wide Smart Endpoint admission."""

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from alembic.migration import MigrationContext
from alembic.operations import Operations
from src.shared.models.smart_endpoint import SmartEndpointEvent, SmartEndpointOperation
from tests.migrations.conftest_postgres import pg_server as pg_server
from tests.migrations.conftest_postgres import pg_url as pg_url


@pytest.fixture(params=["sqlite", "postgres"])
def database_url(request):
    return "sqlite:///:memory:" if request.param == "sqlite" else request.getfixturevalue("pg_url")


@pytest.fixture(params=["model", "migration"])
def storage(request, database_url):
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE users (id VARCHAR(255) PRIMARY KEY)"))
        if request.param == "model":
            SmartEndpointOperation.metadata.create_all(connection, tables=[SmartEndpointOperation.__table__, SmartEndpointEvent.__table__])
        else:
            path = Path(__file__).parents[3] / "alembic/versions/184_smart_endpoint_operations.py"
            spec = importlib.util.spec_from_file_location("smart_endpoint_migration", path)
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            with patch.object(migration, "op", Operations(MigrationContext.configure(connection))):
                migration.upgrade()
        connection.execute(text("INSERT INTO users (id) VALUES ('admin')"))
    yield engine
    engine.dispose()


def test_schema_is_platform_wide_and_links_events(storage):
    inspector = inspect(storage)
    assert "org_id" not in {column["name"] for column in inspector.get_columns("smart_endpoint_operations")}
    assert "completed_at" in {column["name"] for column in inspector.get_columns("smart_endpoint_operations")}
    assert any(fk["referred_table"] == "smart_endpoint_operations" for fk in inspector.get_foreign_keys("smart_endpoint_events"))

    with Session(storage) as session:
        operation = SmartEndpointOperation(action="enable", idempotency_key="key-1", request_digest="digest", actor_user_id="admin")
        session.add(operation)
        session.flush()
        session.add(SmartEndpointEvent(operation_id=operation.id, event_type="enable_admitted"))
        session.commit()
        assert operation.status == "pending"
        assert operation.progress == "admitted"
        assert operation.retries == 0
        assert operation.created_at is not None
        assert session.query(SmartEndpointEvent).one().operation_id == operation.id


@pytest.mark.parametrize("first_status", ["pending", "unknown"])
@pytest.mark.parametrize("second_status", ["pending", "unknown"])
def test_only_one_active_operation_across_statuses(storage, first_status, second_status):
    with Session(storage) as session:
        session.add(SmartEndpointOperation(action="enable", status=first_status, idempotency_key="first", request_digest="a", actor_user_id="admin"))
        session.commit()
        session.add(
            SmartEndpointOperation(action="disable", status=second_status, idempotency_key="second", request_digest="b", actor_user_id="admin")
        )
        with pytest.raises(IntegrityError) as error:
            session.commit()
        if storage.dialect.name == "postgresql":
            assert error.value.orig.diag.constraint_name == "uq_smart_endpoint_active_operation"


def test_completed_operations_do_not_block_admission(storage):
    with Session(storage) as session:
        session.add(SmartEndpointOperation(action="enable", status="succeeded", idempotency_key="first", request_digest="a", actor_user_id="admin"))
        session.add(SmartEndpointOperation(action="disable", status="failed", idempotency_key="second", request_digest="b", actor_user_id="admin"))
        session.add(SmartEndpointOperation(action="disable", status="pending", idempotency_key="third", request_digest="c", actor_user_id="admin"))
        session.commit()
