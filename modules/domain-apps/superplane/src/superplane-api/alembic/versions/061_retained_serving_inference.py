"""Keep verified serving output and placement independent of GPU teardown."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "061_retained_serving_inference"
down_revision = "060_existing_cluster_registration"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "controller_serving_results",
        sa.Column("operation_id", sa.String(255), primary_key=True),
        sa.Column(
            "org_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("organizations.id"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("workspaces.id"),
            nullable=False,
        ),
        sa.Column(
            "deployment_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("deployments.id"),
            nullable=False,
        ),
        sa.Column("allocation_id", sa.String(255), nullable=False),
        sa.Column("plan_digest", sa.String(64), nullable=False),
        sa.Column("deployment_uid", sa.String(255), nullable=False),
        sa.Column("pod_uid", sa.String(255), nullable=False),
        sa.Column("model_name", sa.String(500), nullable=False),
        sa.Column("placement_json", sa.Text(), nullable=False),
        sa.Column("sizing_json", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("redacted", sa.Boolean(), nullable=False),
        sa.Column(
            "captured_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint(
            "octet_length(content)<=4096", name="ck_serving_result_size"
        ),
        sa.CheckConstraint(
            "octet_length(placement_json)<=2048",
            name="ck_serving_result_placement_size",
        ),
        sa.CheckConstraint(
            "octet_length(sizing_json)<=2048", name="ck_serving_result_sizing_size"
        ),
    )


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT 1 FROM controller_serving_results) THEN
            RAISE EXCEPTION 'Retained serving results require this schema; preserve them before rollback';
        END IF;
    END; $$""")
    op.drop_table("controller_serving_results")
