"""Record immutable existing-cluster registration request aliases."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "060_existing_cluster_registration"
down_revision = "059_bootstrap_progress"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "cluster_registration_requests",
        sa.Column(
            "org_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id"),
            primary_key=True,
        ),
        sa.Column("operation_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id"),
            nullable=False,
        ),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("binding_digest", sa.String(64), nullable=False),
        sa.Column("project_id", sa.String(255), nullable=False),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "request_digest ~ '^[0-9a-f]{64}$' AND binding_digest ~ '^[0-9a-f]{64}$'",
            name="registration_digests_hex",
        ),
    )
    op.create_index(
        "ix_registration_workspace", "cluster_registration_requests", ["workspace_id"]
    )


def downgrade():
    op.drop_index(
        "ix_registration_workspace", table_name="cluster_registration_requests"
    )
    op.drop_table("cluster_registration_requests")
