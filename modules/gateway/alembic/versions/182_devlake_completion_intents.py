"""Durable native post-verdict completion intents.

Revision ID: 182_devlake_completion_intents
Revises: 181_atlassian_forge
"""

import sqlalchemy as sa

from alembic import op

revision = "182_devlake_completion_intents"
down_revision = "181_atlassian_forge"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "orchestration_completion_intents",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("org_id", sa.String(255), nullable=False),
        sa.Column("flow_id", sa.String(36), sa.ForeignKey("orchestration_flows.id", ondelete="CASCADE"), nullable=False),
        sa.Column("node_id", sa.String(36), sa.ForeignKey("orchestration_nodes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("decision_id", sa.String(36), sa.ForeignKey("orchestration_decisions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("accepted_plan_hash", sa.String(64), nullable=False),
        sa.Column("accepted_plan_version", sa.Integer(), nullable=False),
        sa.Column("cycle", sa.Integer(), nullable=False),
        sa.Column("repository", sa.String(255), nullable=False),
        sa.Column("provider_repository_id", sa.BigInteger(), nullable=False),
        sa.Column("issue_number", sa.Integer(), nullable=False),
        sa.Column("requirement_revision", sa.String(64), nullable=False),
        sa.Column("issue_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("receipt_ref", sa.String(512), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_orchestration_completion_intents_org_id", "orchestration_completion_intents", ["org_id"])
    op.create_index("ix_orchestration_completion_intents_flow", "orchestration_completion_intents", ["org_id", "flow_id", "node_id"])


def downgrade():
    op.drop_index("ix_orchestration_completion_intents_org_id", table_name="orchestration_completion_intents")
    op.drop_index("ix_orchestration_completion_intents_flow", table_name="orchestration_completion_intents")
    op.drop_table("orchestration_completion_intents")
