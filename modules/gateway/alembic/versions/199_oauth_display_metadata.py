"""Refreshable site labels without changing saved OAuth consent evidence."""

import sqlalchemy as sa

from alembic import op

revision = "199_oauth_display_metadata"
down_revision = "198_product_aws_credentials"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("oauth_connection_bindings", sa.Column("display_metadata", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("oauth_connection_bindings", "display_metadata")
