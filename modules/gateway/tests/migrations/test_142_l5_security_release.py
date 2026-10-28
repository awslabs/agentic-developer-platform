"""Gateway migration installs the module-owned L5 schema at one host head."""

from l5_services.models import DevopsSpaceIntent, EventReceipt, Publication, Run, Work
from l5_services.models.base import Base as L5Base
from sqlalchemy import create_engine, inspect

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from tests.migrations.conftest_postgres import GATEWAY_ROOT


def test_l5_bridge_installs_module_schema_without_split_gateway_heads():
    config = Config(str(GATEWAY_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(GATEWAY_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["154_l5_finops_ownership"]
    migration = scripts.get_revision("142_l5_security_release")
    assert migration.down_revision == "141_normalize_environments"
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
            migration.module.upgrade()
            scripts.get_revision("143_merge_l5_conversations").module.upgrade()
            scripts.get_revision("145_l5_integration_observation").module.upgrade()
            scripts.get_revision("148_l5_results_knowledge").module.upgrade()
            scripts.get_revision("150_l5_devops_native_runs").module.upgrade()
            scripts.get_revision("151_l5_devops_prevention_obs").module.upgrade()
            scripts.get_revision("153_l5_publications").module.upgrade()
            scripts.get_revision("154_l5_finops_ownership").module.upgrade()
            tables = set(inspect(connection).get_table_names())
            assert set(L5Base.metadata.tables) <= tables
            assert Run.__tablename__ in tables and Work.__tablename__ in tables
            assert "l5_service_worker_attempts" in tables
            for model in (Run, Work, DevopsSpaceIntent, EventReceipt, Publication):
                assert {column["name"] for column in inspect(connection).get_columns(model.__tablename__)} == set(model.__table__.columns.keys())
            try:
                migration.module.downgrade()
            except RuntimeError as error:
                assert "retains work history" in str(error)
            else:
                raise AssertionError("releasing L5 work history cannot be silently downgraded")
            assert set(L5Base.metadata.tables) <= set(inspect(connection).get_table_names())
    finally:
        engine.dispose()
