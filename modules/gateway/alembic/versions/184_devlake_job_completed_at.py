"""Keep native collection completion distinct from historical row updates.

Revision ID: 184_devlake_job_completed_at
Revises: 183_devlake_completion_cursor
"""

import sqlalchemy as sa

from alembic import op

revision = "184_devlake_job_completed_at"
down_revision = "183_devlake_completion_cursor"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("product_operations", sa.Column("completed_at", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("product_operations", "completed_at")
