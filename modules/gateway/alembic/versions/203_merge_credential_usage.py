"""Join credential deletion receipts and immutable usage export history."""

revision = "203_merge_credential_usage"
down_revision = ("202_credential_receipt_labels", "201_usage_receipt_timestamp")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
