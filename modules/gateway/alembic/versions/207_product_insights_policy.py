"""Persist revisioned Product Insights opt-in and bounded source selections."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "207_product_insights_policy"
down_revision = "206_merge_architecture_setup"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "product_insights_policies",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("product_id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(255), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("feeds", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("interval_seconds", sa.BigInteger(), nullable=False, server_default="600"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("revision >= 1"),
        sa.CheckConstraint("interval_seconds BETWEEN 300 AND 900"),
        sa.ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        sa.ForeignKeyConstraint(["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"]),
    )


def downgrade():
    op.drop_table("product_insights_policies")
