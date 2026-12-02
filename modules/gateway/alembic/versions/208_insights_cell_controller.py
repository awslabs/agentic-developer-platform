"""Separate Insights controller authority from collector credentials and leases."""

import sqlalchemy as sa

from alembic import op

revision = "208_insights_cell_controller"
down_revision = "207_product_insights_policy"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("connector_cells", sa.Column("insights_controller_id", sa.String(255), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM connector_cells WHERE insights_controller_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Explicit controller bindings exist; refusing to discard authority")
    op.drop_column("connector_cells", "insights_controller_id")
