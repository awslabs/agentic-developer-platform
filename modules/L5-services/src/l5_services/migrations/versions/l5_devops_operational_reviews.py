"""Durable custom SRE review definitions and bounded trigger journals."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "l5_devops_operational_reviews"
down_revision = "l5_setup_autofill"
branch_labels = None
depends_on = None


def upgrade():
    payload = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "l5_devops_operational_reviews",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("review_id", sa.String(36), primary_key=True),
        sa.Column("product_id", sa.String(255), nullable=False),
        sa.Column("project_id", sa.String(255), nullable=False),
        sa.Column("binding_id", sa.String(36), nullable=False),
        sa.Column("configuration_revision", sa.Integer(), nullable=False),
        sa.Column("binding_generation", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("definition", payload, nullable=False),
        sa.Column("definition_hash", sa.String(64), nullable=False),
        sa.Column("prompt", sa.String(50000), nullable=False),
        sa.Column("native_space_id", sa.String(255), nullable=False),
        sa.Column("native_asset_ref", payload),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("last_error", payload),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "binding_id", "name"),
        sa.ForeignKeyConstraint(["tenant_id", "binding_id"], ["l5_service_bindings.tenant_id", "l5_service_bindings.binding_id"]),
    )
    op.create_table(
        "l5_devops_operational_review_runs",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("run_id", sa.String(36), primary_key=True),
        sa.Column("review_id", sa.String(36), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("request", payload, nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("native_trigger_id", sa.String(255)),
        sa.Column("native_task_id", sa.String(255)),
        sa.Column("native_execution_id", sa.String(255)),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("cleanup_state", sa.String(32), nullable=False),
        sa.Column("last_error", payload),
        sa.Column("result_id", sa.String(36)),
        sa.ForeignKeyConstraint(["tenant_id", "review_id"], ["l5_devops_operational_reviews.tenant_id", "l5_devops_operational_reviews.review_id"]),
        sa.ForeignKeyConstraint(["tenant_id", "run_id"], ["l5_service_runs.tenant_id", "l5_service_runs.run_id"]),
    )


def downgrade():
    # Check both journals before any DDL: even a definition with an unknown
    # create outcome or a completed/paused run retains native ownership.
    for table in ("l5_devops_operational_review_runs", "l5_devops_operational_reviews"):
        if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
            raise RuntimeError("Native operational review ownership and execution history must survive rollback; keep both journals")
    op.drop_table("l5_devops_operational_review_runs")
    op.drop_table("l5_devops_operational_reviews")
