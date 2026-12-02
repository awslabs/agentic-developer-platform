"""Retain credential history and a retryable secret deletion receipt."""

import sqlalchemy as sa

from alembic import op

revision = "201_credential_deletion_receipt"
down_revision = "200_gitlab_security_documents"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("user_credentials", sa.Column("deletion_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("user_credentials", sa.Column("deletion_completed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("user_credentials", "deletion_completed_at")
    op.drop_column("user_credentials", "deletion_requested_at")
