"""Exercise preparation ownership preservation and actual migration DDL."""

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("credential_migration", ROOT / "alembic/versions/205_gitlab_credential_preparation.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def test_revision_has_one_valid_head():
    scripts = ScriptDirectory(str(ROOT / "alembic"))
    assert len(scripts.get_heads()) == 1
    assert migration.revision in {item.revision for item in scripts.walk_revisions()}
    assert migration.down_revision == "204_merge_native_collection"
    assert len(migration.revision) <= 32


def test_upgrade_preserves_normal_enrollment_and_downgrade_preserves_intent():
    with sa.create_engine("sqlite://").begin() as conn:
        conn.execute(
            sa.text("CREATE TABLE product_gitlab_automation (product_id TEXT PRIMARY KEY, enabled BOOLEAN NOT NULL, repositories TEXT NOT NULL)")
        )
        conn.execute(sa.text("INSERT INTO product_gitlab_automation VALUES ('normal', true, '[\"retained\"]')"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            assert tuple(conn.execute(sa.text("SELECT * FROM product_gitlab_automation")).first()) == ("normal", 1, '["retained"]', None)
            for enabled, project_id in [(True, 12), (False, 0), (False, -1)]:
                with pytest.raises(sa.exc.IntegrityError):
                    conn.execute(
                        sa.text("INSERT INTO product_gitlab_automation VALUES ('invalid', :enabled, '[]', :project_id)"),
                        {"enabled": enabled, "project_id": project_id},
                    )
            conn.execute(sa.text("INSERT INTO product_gitlab_automation VALUES ('prepared', false, '[]', 12)"))
            with pytest.raises(RuntimeError, match="refusing to discard"):
                migration.downgrade()
            assert (
                conn.execute(
                    sa.text("SELECT credential_preparation_project_id FROM product_gitlab_automation WHERE product_id='prepared'")
                ).scalar_one()
                == 12
            )
            conn.execute(sa.text("UPDATE product_gitlab_automation SET credential_preparation_project_id=NULL"))
            migration.downgrade()
            assert "credential_preparation_project_id" not in {column["name"] for column in sa.inspect(conn).get_columns("product_gitlab_automation")}
            assert (
                conn.execute(sa.text("SELECT repositories FROM product_gitlab_automation WHERE product_id='normal'")).scalar_one() == '["retained"]'
            )
