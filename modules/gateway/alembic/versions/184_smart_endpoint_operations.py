"""Platform-wide Smart Endpoint admission operations and events."""

import sqlalchemy as sa

from alembic import op

revision = "184_smart_endpoint_operations"
down_revision = "183_product_profile_config"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "smart_endpoint_operations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False, unique=True),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("actor_user_id", sa.String(255), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("progress", sa.String(64), nullable=False),
        sa.Column("lease_owner", sa.String(128)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("retries", sa.Integer(), nullable=False),
        sa.Column("error_class", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("action IN ('enable', 'disable')", name="ck_smart_endpoint_operation_action"),
        sa.CheckConstraint("status IN ('pending', 'unknown', 'succeeded', 'failed')", name="ck_smart_endpoint_operation_status"),
    )
    op.create_index(
        "uq_smart_endpoint_active_operation",
        "smart_endpoint_operations",
        [sa.text("(1)")],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'unknown')"),
        sqlite_where=sa.text("status IN ('pending', 'unknown')"),
    )
    op.create_table(
        "smart_endpoint_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("operation_id", sa.String(36), sa.ForeignKey("smart_endpoint_operations.id"), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("smart_endpoint_events")
    op.drop_index("uq_smart_endpoint_active_operation", table_name="smart_endpoint_operations")
    op.drop_table("smart_endpoint_operations")
