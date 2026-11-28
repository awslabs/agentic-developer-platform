"""Opt in to budgeted Dev Box lease renewal without changing existing fixed leases."""

import sqlalchemy as sa

from alembic import op

revision = "211_dev_box_lease_mode"
down_revision = "210_merge_gitlab_supervisor"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dev_box_policies", sa.Column("lease_mode", sa.String(16), nullable=False, server_default="fixed"))
    op.add_column("dev_boxes", sa.Column("lease_renewal", sa.JSON()))


def downgrade():
    op.drop_column("dev_boxes", "lease_renewal")
    op.drop_column("dev_box_policies", "lease_mode")
