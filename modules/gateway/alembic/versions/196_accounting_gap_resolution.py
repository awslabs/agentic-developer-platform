"""Preserve gap history while allowing verified settlement to resolve it."""

import sqlalchemy as sa

from alembic import op

revision = "196_accounting_gap_resolution"
down_revision = "195_managed_gitlab_sources"
branch_labels = None
depends_on = None


def upgrade():
    # No backfill: a historical audit row is not proof of settlement.
    op.add_column("budget_accounting_gaps", sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    # Do not discard settlement audit history or silently re-block resolved work.
    if op.get_bind().execute(sa.text("SELECT 1 FROM budget_accounting_gaps WHERE resolved_at IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Resolved accounting history exists; refusing to discard it")
    op.drop_column("budget_accounting_gaps", "resolved_at")
