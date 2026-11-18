"""Expand only managed source kinds and refuse rollback over document history."""

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_document_upgrade_preserves_repositories_and_provider_boundary(pg_url):
    path = Path(__file__).resolve().parents[2] / "alembic/versions/200_gitlab_security_documents.py"
    spec = importlib.util.spec_from_file_location("gitlab_documents_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(pg_url)
    with engine.begin() as connection:
        connection.execute(
            text("""CREATE TABLE product_source_bindings (
            id text PRIMARY KEY, provider text, kind text, managed_gitlab_product_id text,
            CONSTRAINT ck_source_binding_managed_gitlab CHECK (
                managed_gitlab_product_id IS NULL OR (provider = 'gitlab' AND kind = 'repository')))
        """)
        )
        connection.execute(text("INSERT INTO product_source_bindings VALUES ('repo', 'gitlab', 'repository', 'product')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        connection.execute(text("INSERT INTO product_source_bindings VALUES ('doc', 'gitlab', 'document', 'product')"))
        for provider, kind in (("github", "document"), ("gitlab", "tracker")):
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text("INSERT INTO product_source_bindings VALUES ('foreign', :provider, :kind, 'product')"), {"provider": provider, "kind": kind}
                )
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="document history exists"):
                migration.downgrade()
        assert connection.scalar(text("SELECT count(*) FROM product_source_bindings")) == 2
        connection.execute(text("DELETE FROM product_source_bindings WHERE id = 'doc'"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert connection.scalar(text("SELECT count(*) FROM product_source_bindings WHERE id = 'repo'")) == 1
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(text("INSERT INTO product_source_bindings VALUES ('doc', 'gitlab', 'document', 'product')"))
    engine.dispose()
