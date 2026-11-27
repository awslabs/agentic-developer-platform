"""One human-authorized serving capacity strategy with bounded native children.

Revision ID: 065
Revises: 064
"""

from alembic import op
import sqlalchemy as sa

revision = "065_capacity_requests"
down_revision = "064_serving_result_delivery"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "capacity_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("org_id", sa.String(255), nullable=False),
        sa.Column("workspace_id", sa.String(255), nullable=False),
        sa.Column("requester", sa.String(255), nullable=False),
        sa.Column("product_run_id", sa.String(255), nullable=False),
        sa.Column("approval_id", sa.String(64), nullable=False, unique=True),
        sa.Column("request_payload", sa.Text(), nullable=False),
        sa.Column("plan_digest", sa.String(64), nullable=False),
        sa.Column("strategy_json", sa.Text(), nullable=False),
        sa.Column("workload_receipt_json", sa.Text(), nullable=True),
        sa.Column("workload_manifest_json", sa.Text(), nullable=True),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("desired_nodes", sa.BigInteger(), nullable=False),
        sa.Column("max_cost_micros", sa.BigInteger(), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint("desired_nodes > 0 AND max_cost_micros > 0"),
    )
    op.create_table(
        "capacity_allocations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "capacity_request_id",
            sa.String(36),
            sa.ForeignKey("capacity_requests.id"),
            nullable=False,
        ),
        *[
            sa.Column(k, sa.String(255), nullable=False)
            for k in ("org_id", "workspace_id", "requester")
        ],
        sa.Column("request_id", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("request_payload", sa.Text(), nullable=False),
        sa.Column("body_json", sa.Text(), nullable=False),
        sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("profile_id", sa.String(63), nullable=False),
        sa.Column("deployment_id", sa.String(36), nullable=False),
        sa.Column("operation_id", sa.String(36), nullable=True),
        sa.Column("allocation_id", sa.String(36), nullable=False),
        sa.Column("cluster_name", sa.String(63), nullable=False),
        *[
            sa.Column(k, sa.BigInteger(), nullable=False)
            for k in ("nodes", "cost_micros", "resource_units", "runtime_seconds")
        ],
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.UniqueConstraint(
            "org_id", "workspace_id", "request_id", name="uq_capacity_child_request"
        ),
        sa.UniqueConstraint(
            "org_id",
            "workspace_id",
            "requester",
            "request_digest",
            name="uq_capacity_child_digest",
        ),
        sa.CheckConstraint(
            "nodes > 0 AND cost_micros > 0 AND resource_units > 0 AND runtime_seconds > 0"
        ),
        sa.CheckConstraint("state IN ('reserved','admitted','cleaned')"),
    )
    op.create_table(
        "capacity_slots",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column(
            "allocation_id",
            sa.String(36),
            sa.ForeignKey("capacity_allocations.id"),
            nullable=False,
        ),
        sa.Column("cluster_arn", sa.String(255), nullable=False),
        sa.Column("gateway_instance_id", sa.String(64), nullable=False),
        sa.Column("gateway_vpc_ip", sa.String(64), nullable=False),
        sa.Column("node_tunnel_ip", sa.String(64), nullable=False),
        sa.UniqueConstraint(
            "gateway_instance_id", "gateway_vpc_ip", name="uq_capacity_gateway_ip"
        ),
        sa.UniqueConstraint(
            "gateway_instance_id", "node_tunnel_ip", name="uq_capacity_tunnel_ip"
        ),
    )


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM capacity_requests) THEN
            RAISE EXCEPTION 'capacity authority and workload ownership must be preserved before rollback';
        END IF;
    END; $$""")
    op.drop_table("capacity_slots")
    op.drop_table("capacity_allocations")
    op.drop_table("capacity_requests")
