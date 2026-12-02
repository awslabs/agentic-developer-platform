"""Rotate bounded post-verdict work across eligible accepted plans.

Revision ID: 183_devlake_completion_cursor
Revises: 182_devlake_completion_intents
"""

import sqlalchemy as sa

from alembic import op

revision = "183_devlake_completion_cursor"
down_revision = "182_devlake_completion_intents"
branch_labels = None
depends_on = None


def upgrade():
    cursor = op.create_table(
        "orchestration_completion_cursor",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plan_created_at", sa.DateTime(timezone=True)),
        sa.Column("plan_id", sa.String(36)),
    )
    op.bulk_insert(cursor, [{"id": 1, "plan_created_at": None, "plan_id": None}])


def downgrade():
    op.drop_table("orchestration_completion_cursor")
