"""Add linked repair journals without rewriting original remediation receipts."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "l5_security_repair_attempts"
down_revision = "l5_security_remediation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "l5_security_remediation_attempts",
        sa.Column("tenant_id", sa.String(255), primary_key=True),
        sa.Column("result_id", sa.String(36), primary_key=True),
        sa.Column("artifact_id", sa.String(255), primary_key=True),
        sa.Column("attempt_id", sa.String(36), primary_key=True),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.String(255), nullable=False),
        sa.Column("predecessor_task_id", sa.String(40), nullable=False),
        sa.Column("predecessor_attempt_id", sa.String(36), nullable=True),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("root_digest", sa.String(64), nullable=False),
        sa.Column("predecessor_digest", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column(
            "eligibility",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "receipt",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "result_id", "artifact_id"],
            [
                "l5_security_remediations.tenant_id",
                "l5_security_remediations.result_id",
                "l5_security_remediations.artifact_id",
            ],
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "result_id",
            "artifact_id",
            "predecessor_task_id",
            name="uq_l5_repair_predecessor",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "result_id",
            "artifact_id",
            "idempotency_key",
            name="uq_l5_repair_retry_key",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "result_id",
            "artifact_id",
            "attempt_number",
            name="uq_l5_repair_ordinal",
        ),
        sa.CheckConstraint(
            "attempt_number >= 2 AND attempt_number <= 32", name="ck_l5_repair_ordinal"
        ),
    )


def downgrade():
    # Application rollback must not discard an admitted successor or its
    # idempotency identity. An empty, unused installation can be reversed.
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM l5_security_remediation_attempts LIMIT 1"))
        .first()
    ):
        raise RuntimeError("Retain linked repair attempts during application rollback.")
    op.drop_table("l5_security_remediation_attempts")
