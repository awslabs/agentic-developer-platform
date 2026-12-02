"""Freeze the settlement event time for source-owned usage snapshots."""

import sqlalchemy as sa

from alembic import op

revision = "201_usage_receipt_timestamp"
down_revision = "200_gitlab_security_documents"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "budget_settlement_receipts",
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
    )
    op.create_table(
        "usage_export_snapshots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("scope", sa.JSON(), nullable=False),
        sa.Column("high_watermark", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_usage_export_snapshots_expires_at", "usage_export_snapshots", ["expires_at"])
    op.create_table(
        "usage_export_snapshot_lines",
        sa.Column("snapshot_id", sa.String(36), sa.ForeignKey("usage_export_snapshots.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("source_sequence", sa.BigInteger(), primary_key=True),
        sa.Column("source_event_id", sa.String(512), primary_key=True),
        sa.Column("item", sa.JSON(), nullable=False),
    )


def downgrade():
    raise RuntimeError("Settlement event times must survive rollback; keep the additive column")
