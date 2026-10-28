"""Join the applied native-team lineage with the current main release lineage."""

revision = "156_join_integration_rc"
down_revision = ("145_merge_request_logs", "155_l5_publication_retry")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
