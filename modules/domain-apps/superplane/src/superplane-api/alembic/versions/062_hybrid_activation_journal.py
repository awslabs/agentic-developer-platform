"""Operation-owned hybrid activation intents; no activation code is stored."""

import sqlalchemy as sa
from alembic import op

revision = "062_hybrid_activation_journal"
down_revision = "061_retained_serving_inference"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "controller_hybrid_activations",
        sa.Column("reference", sa.String(255), primary_key=True),
        sa.Column("operation_id", sa.String(255), nullable=False),
        sa.Column("org_id", sa.String(255), nullable=False),
        sa.Column("workspace_id", sa.String(255), nullable=False),
        sa.Column("allocation_id", sa.String(255), nullable=False),
        sa.Column("plan_digest", sa.String(64), nullable=False),
        sa.Column("step_key", sa.String(255), nullable=False),
        sa.Column("instance_id", sa.String(32), nullable=False),
        sa.Column("region", sa.String(32), nullable=False),
        sa.Column("cluster_region", sa.String(32), nullable=False),
        sa.Column("account_id", sa.String(12), nullable=False),
        sa.Column("secret_ref", sa.String(255), nullable=False),
        sa.Column("activation_id", sa.String(64)),
        sa.Column("state", sa.String(16), nullable=False, server_default="prepared"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.UniqueConstraint(
            "operation_id", "instance_id", name="uq_hybrid_activation_instance"
        ),
        sa.CheckConstraint(
            "state IN ('prepared','creating','created','publishing','published','uncertain','cleaning','cleaned')",
            name="ck_hybrid_activation_state",
        ),
        sa.CheckConstraint(
            "activation_id IS NULL OR state NOT IN ('prepared','creating')",
            name="ck_hybrid_activation_handle",
        ),
    )
    op.create_index(
        "ix_hybrid_activation_allocation",
        "controller_hybrid_activations",
        ["org_id", "workspace_id", "allocation_id"],
    )


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT 1 FROM controller_hybrid_activations) THEN
            RAISE EXCEPTION 'hybrid activation evidence must be preserved before rollback';
        END IF;
    END; $$""")
    op.drop_index(
        "ix_hybrid_activation_allocation", table_name="controller_hybrid_activations"
    )
    op.drop_table("controller_hybrid_activations")
