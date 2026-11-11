"""Product GitLab automation intent; no credentials or external mutations."""

import sqlalchemy as sa

from alembic import op

revision = "190_gitlab_automation"
down_revision = "189_haiku55_pricing"
branch_labels = None
depends_on = None


def upgrade():
    # A code rollback retains this intent and its external credential bindings.
    # Re-upgrading must reuse those rows instead of trying to recreate the table.
    if sa.inspect(op.get_bind()).has_table("product_gitlab_automation"):
        return
    op.create_table(
        "product_gitlab_automation",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("product_id", sa.String(36), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("default_project_id", sa.String(255), nullable=False),
        sa.Column("personas", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(24), nullable=False, server_default="preparing"),
        sa.Column("error_code", sa.String(64)),
        sa.Column("repositories", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("updated_by", sa.String(255), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
    )


def downgrade():
    # Preserve intent across a code rollback; external credentials still exist.
    pass
