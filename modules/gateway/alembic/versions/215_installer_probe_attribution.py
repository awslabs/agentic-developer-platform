"""Permit honest system attribution for installer-prepared probe destinations."""

import sqlalchemy as sa

from alembic import op

revision = "215_installer_probe_attribution"
down_revision = "214_devops_operational_reviews"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("bedrock_destination_registry", "registered_by_user_id", existing_type=sa.String(255), nullable=True)


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM bedrock_destination_registry WHERE registered_by_user_id IS NULL LIMIT 1")).first():
        raise RuntimeError("Installer destination attribution must survive rollback; retain its registry and audit evidence")
    op.alter_column("bedrock_destination_registry", "registered_by_user_id", existing_type=sa.String(255), nullable=False)
