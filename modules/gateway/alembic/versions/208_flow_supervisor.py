"""Optional flow-wide supervisor and durable guidance journal."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "208_flow_supervisor"
down_revision = "207_product_insights_policy"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "orchestration_supervisors",
        sa.Column("flow_id", sa.String(length=36), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.String(length=255), nullable=False),
        sa.Column("active_check_id", sa.String(length=36), nullable=True),
        sa.Column("last_serviced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_trigger", sa.String(length=64), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("error", sa.String(length=512), nullable=True),
        sa.Column("model_id", sa.String(length=255), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("org_id", sa.String(length=255), nullable=False),
        sa.ForeignKeyConstraint(["flow_id"], ["orchestration_flows.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("flow_id"),
    )
    op.create_index(op.f("ix_orchestration_supervisors_last_serviced_at"), "orchestration_supervisors", ["last_serviced_at"], unique=False)
    op.create_index(op.f("ix_orchestration_supervisors_next_check_at"), "orchestration_supervisors", ["next_check_at"], unique=False)
    op.create_index(op.f("ix_orchestration_supervisors_org_id"), "orchestration_supervisors", ["org_id"], unique=False)
    op.create_table(
        "orchestration_supervisor_checks",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("flow_id", sa.String(length=36), nullable=False),
        sa.Column("setting_revision", sa.Integer(), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("trigger", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("submit", sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"), nullable=False),
        sa.Column("report", sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"), nullable=True),
        sa.Column("charged_usd", sa.Numeric(precision=18, scale=8), nullable=False),
        sa.Column("cost_settled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("reservation_released", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("org_id", sa.String(length=255), nullable=False),
        sa.ForeignKeyConstraint(["flow_id"], ["orchestration_flows.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id"),
    )
    op.create_index(op.f("ix_orchestration_supervisor_checks_flow_id"), "orchestration_supervisor_checks", ["flow_id"], unique=False)
    op.create_index(op.f("ix_orchestration_supervisor_checks_org_id"), "orchestration_supervisor_checks", ["org_id"], unique=False)
    op.create_table(
        "orchestration_supervisor_guidance",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("check_id", sa.String(length=36), nullable=False),
        sa.Column("node_id", sa.String(length=36), nullable=False),
        sa.Column("run_id", sa.String(length=255), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("instruction", sa.Text(), nullable=False),
        sa.Column("context", sa.Text(), nullable=False),
        sa.Column("request_body", sa.Text(), nullable=False),
        sa.Column("grant_ref", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(length=512), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("org_id", sa.String(length=255), nullable=False),
        sa.ForeignKeyConstraint(["check_id"], ["orchestration_supervisor_checks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_orchestration_supervisor_guidance_check_id"), "orchestration_supervisor_guidance", ["check_id"], unique=False)
    op.create_index(op.f("ix_orchestration_supervisor_guidance_org_id"), "orchestration_supervisor_guidance", ["org_id"], unique=False)
    defaults = sa.table(
        "persona_platform_defaults",
        sa.column("persona_key", sa.String),
        sa.column("compatibility_class", sa.String),
        sa.column("canonical_model_id", sa.String),
        sa.column("harness_contract_revision", sa.String),
        sa.column("revision", sa.Integer),
        sa.column("updated_by", sa.String),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.execute(
        defaults.insert().values(
            persona_key="agent-task-flow-supervisor",
            compatibility_class="anthropic_messages",
            canonical_model_id="global.anthropic.claude-opus-5-5",
            harness_contract_revision="task-messages-v1",
            revision=1,
            updated_by="migration:208_flow_supervisor",
            updated_at=sa.func.now(),
        )
    )


def downgrade():
    op.execute(
        "DELETE FROM persona_platform_defaults WHERE persona_key = 'agent-task-flow-supervisor' AND updated_by = 'migration:208_flow_supervisor'"
    )
    for name in ("orchestration_supervisor_guidance", "orchestration_supervisor_checks", "orchestration_supervisors"):
        op.drop_table(name)
