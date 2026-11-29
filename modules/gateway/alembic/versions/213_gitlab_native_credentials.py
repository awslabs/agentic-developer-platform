"""Dedicated project bot intent for AWS DevOps code review."""

import sqlalchemy as sa

from alembic import op

revision = "213_gitlab_native_credentials"
down_revision = "211_dev_box_lease_mode"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "product_gitlab_integration_credentials",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("product_id", sa.String(36), primary_key=True),
        sa.Column("native_project_id", sa.BigInteger(), primary_key=True),
        sa.Column("purpose", sa.String(64), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("repository", sa.String(512)),
        sa.Column("agent_user_id", sa.BigInteger()),
        sa.Column("credential_ref", sa.String(1024)),
        sa.Column("credential_expires_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(64)),
        sa.Column("updated_by", sa.String(255), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        sa.CheckConstraint("native_project_id > 0", name="ck_gitlab_integration_project"),
        sa.CheckConstraint("purpose = 'aws_devops_code_review'", name="ck_gitlab_integration_purpose"),
    )


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM product_gitlab_integration_credentials LIMIT 1")).first():
        raise RuntimeError("Provider credential ownership exists; reconcile it before removing its journal")
    op.drop_table("product_gitlab_integration_credentials")
