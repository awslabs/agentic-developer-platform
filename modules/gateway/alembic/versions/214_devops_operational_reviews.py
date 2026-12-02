"""Install durable operational review definitions and scheduled run receipts."""

revision = "214_devops_operational_reviews"
down_revision = "213_gitlab_native_credentials"
branch_labels = None
depends_on = None


def upgrade():
    from l5_services.migrations.versions import l5_devops_operational_reviews

    l5_devops_operational_reviews.upgrade()


def downgrade():
    from l5_services.migrations.versions import l5_devops_operational_reviews

    l5_devops_operational_reviews.downgrade()
