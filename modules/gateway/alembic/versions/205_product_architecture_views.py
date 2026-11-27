"""Save Product architecture selections without copying protected source content."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "205_product_architecture_views"
down_revision = "204_merge_native_collection"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "product_architecture_views",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("product_id", sa.String(36), primary_key=True),
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("source_ids", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("created_by", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
    )
    op.create_index("ix_product_architecture_views_product", "product_architecture_views", ["tenant_id", "product_id", "created_at"])


def downgrade():
    op.drop_table("product_architecture_views")
