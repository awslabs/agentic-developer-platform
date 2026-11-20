"""Join native collection delegation and credential/usage history."""

revision = "204_merge_native_collection"
down_revision = ("203_native_gitlab_delegation", "203_merge_credential_usage")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
