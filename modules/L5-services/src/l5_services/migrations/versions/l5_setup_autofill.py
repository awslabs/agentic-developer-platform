"""Persist per-capability setup drafts without changing native configuration."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "l5_setup_autofill"
down_revision = "l5_security_repair_attempts"
branch_labels = None
depends_on = None


def upgrade():
    payload = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "l5_service_setup_drafts",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("draft_id", sa.String(36), primary_key=True),
        *(
            sa.Column(name, sa.String(255), nullable=False)
            for name in ("product_id", "project_id", "owner_id")
        ),
        sa.Column("service_id", sa.String(32), nullable=False),
        sa.Column("capability", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("values", payload, nullable=False),
        sa.Column("selection", payload, nullable=False),
        sa.Column("task", payload, nullable=True),
        sa.UniqueConstraint(
            "tenant_id",
            "product_id",
            "project_id",
            "owner_id",
            "service_id",
            "capability",
        ),
    )


def downgrade():
    from l5_services.migrations.retained_downgrade import require_empty

    require_empty("l5_service_setup_drafts")
    op.drop_table("l5_service_setup_drafts")
