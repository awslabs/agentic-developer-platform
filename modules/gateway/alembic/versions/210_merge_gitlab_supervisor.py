"""Join GitLab credential preparation and the released Insights/supervisor schema."""

revision = "210_merge_gitlab_supervisor"
down_revision = ("205_gitlab_credential_prepare", "209_merge_insights_supervisor")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
