"""Tenant-scoped self-service Smart Endpoint preferences."""

import sqlalchemy as sa

from alembic import op

revision = "185_smart_endpoint_preference"
down_revision = "184_smart_endpoint_operations"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "smart_endpoint_preferences",
        sa.Column("id", sa.String(255), primary_key=True),
        sa.Column("org_id", sa.String(255), nullable=False),
        sa.Column("principal_kind", sa.String(16), nullable=False),
        sa.Column("principal_id", sa.String(255), nullable=False),
        sa.Column("persona_key", sa.String(64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.String(255), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("org_id", "principal_kind", "principal_id", "persona_key", name="uq_smart_endpoint_pref_scope"),
        sa.CheckConstraint("principal_kind IN ('human', 'service_account')", name="ck_smart_endpoint_pref_kind"),
    )
    op.create_index("ix_smart_endpoint_preferences_org_id", "smart_endpoint_preferences", ["org_id"])
    op.create_index("ix_smart_endpoint_preferences_principal_id", "smart_endpoint_preferences", ["principal_id"])


def downgrade():
    op.drop_index("ix_smart_endpoint_preferences_principal_id", table_name="smart_endpoint_preferences")
    op.drop_index("ix_smart_endpoint_preferences_org_id", table_name="smart_endpoint_preferences")
    op.drop_table("smart_endpoint_preferences")
