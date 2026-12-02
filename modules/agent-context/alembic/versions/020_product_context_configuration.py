"""Immutable Product Context configuration history.

Revision ID: 020_product_context_config
Revises: 019_product_understanding
"""

from alembic import op

revision = "020_product_context_config"
down_revision = "019_product_understanding"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE product_context_configurations (
        tenant_id text NOT NULL,
        product_id text NOT NULL,
        revision bigint NOT NULL CHECK (revision > 0),
        schema_version integer NOT NULL CHECK (schema_version = 1),
        configuration jsonb NOT NULL CHECK (jsonb_typeof(configuration) = 'object'),
        updated_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT NOW(),
        PRIMARY KEY (tenant_id, product_id, revision)
    )""")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM product_context_configurations) THEN
            RAISE EXCEPTION 'Retain Product Context configuration history';
        END IF;
    END $$""")
    op.execute("DROP TABLE product_context_configurations")
