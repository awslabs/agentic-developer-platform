"""Retain reviewed Continuum patch handoffs and verification receipts."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "l5_security_remediation"
down_revision = "l5_knowledge_effects"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("l5_security_remediations",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("result_id", sa.String(36), primary_key=True),
        sa.Column("artifact_id", sa.String(255), primary_key=True),
        sa.Column("actor_id", sa.String(255), nullable=False),
        sa.Column("receipt", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id", "result_id"], ["l5_service_result_details.tenant_id", "l5_service_result_details.result_id"]))


def downgrade():
    op.drop_table("l5_security_remediations")
