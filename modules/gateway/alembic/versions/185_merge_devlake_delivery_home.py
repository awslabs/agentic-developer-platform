"""Join the DevLake and Product delivery home migration histories."""

revision = "185_merge_devlake_delivery_home"
down_revision = ("184_devlake_job_completed_at", "182_product_delivery_home")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
