"""The Gateway bridge installs the L5-owned schema and protects retained drafts."""

import pytest
from l5_services.models.setup_draft import SetupDraft
from sqlalchemy import create_engine, inspect

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT


def test_bridge_schema_and_retained_draft_rollback():
    bridge = ScriptDirectory(str(GATEWAY_ROOT / "alembic")).get_revision("205_l5_setup_autofill").module
    with create_engine("sqlite://").begin() as connection, Operations.context(MigrationContext.configure(connection)):
        bridge.upgrade()
        assert {c["name"] for c in inspect(connection).get_columns(SetupDraft.__tablename__)} == set(SetupDraft.__table__.columns.keys())
        connection.execute(
            SetupDraft.__table__.insert().values(
                tenant_id="tenant",
                draft_id="draft",
                owner_id="user",
                product_id="product",
                project_id="project",
                service_id="devops",
                capability="release_readiness",
                revision=1,
                values={},
                selection={},
            )
        )
        with pytest.raises(RuntimeError, match="discard retained data"):
            bridge.downgrade()
        connection.execute(SetupDraft.__table__.delete())
        bridge.downgrade()
        assert SetupDraft.__tablename__ not in inspect(connection).get_table_names()
