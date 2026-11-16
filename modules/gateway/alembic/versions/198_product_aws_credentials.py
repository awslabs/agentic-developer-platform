"""Product-owned AWS credentials, isolated from organization-wide credentials."""

import sqlalchemy as sa

from alembic import op

revision = "198_product_aws_credentials"
down_revision = "197_l5_security_repair_attempts"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("user_credentials") as batch:
        batch.add_column(sa.Column("product_id", sa.String(36), nullable=True))
        batch.create_foreign_key("fk_credential_product", "products", ["org_id", "product_id"], ["tenant_id", "id"])
        batch.create_check_constraint(
            "ck_credential_product_owner",
            "product_id IS NULL OR (user_id IS NULL AND team_id IS NULL AND domain_app_id IS NULL)",
        )
        batch.create_index(
            "uq_user_credentials_product_service_label",
            ["org_id", "product_id", "service", "label"],
            unique=True,
            postgresql_where=sa.text("expires_at IS NULL"),
            sqlite_where=sa.text("expires_at IS NULL"),
        )


def downgrade():
    # Removing ownership would turn product credentials into tenant-wide grants.
    if op.get_bind().execute(sa.text("SELECT 1 FROM user_credentials WHERE product_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Remove product AWS connection records before downgrading.")
    with op.batch_alter_table("user_credentials") as batch:
        batch.drop_index("uq_user_credentials_product_service_label")
        batch.drop_constraint("ck_credential_product_owner", type_="check")
        batch.drop_constraint("fk_credential_product", type_="foreignkey")
        batch.drop_column("product_id")
