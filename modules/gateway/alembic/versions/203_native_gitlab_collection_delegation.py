"""Delegate managed GitLab collection through the existing Product home."""

import sqlalchemy as sa

from alembic import op

revision = "203_native_gitlab_delegation"
down_revision = "202_credential_receipt_labels"
branch_labels = None
depends_on = None

TABLE = "credential_service_delegations"
EXACTLY_ONE = (
    "(CASE WHEN credential_id IS NOT NULL THEN 1 ELSE 0 END + "
    "CASE WHEN installation_id IS NOT NULL THEN 1 ELSE 0 END + "
    "CASE WHEN managed_gitlab_product_id IS NOT NULL THEN 1 ELSE 0 END) = 1"
)


def upgrade():
    op.add_column(TABLE, sa.Column("managed_gitlab_product_id", sa.String(36), nullable=True))
    op.create_foreign_key(
        "fk_delegation_gitlab_home",
        TABLE,
        "product_gitlab_homes",
        ["tenant_id", "managed_gitlab_product_id"],
        ["tenant_id", "product_id"],
    )
    op.drop_constraint("ck_service_delegation_source", TABLE, type_="check")
    op.create_check_constraint("ck_service_delegation_source", TABLE, EXACTLY_ONE)


def downgrade():
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {TABLE} WHERE managed_gitlab_product_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Native collection delegation exists; refusing a rollback that would discard it")
    op.drop_constraint("ck_service_delegation_source", TABLE, type_="check")
    op.drop_constraint("fk_delegation_gitlab_home", TABLE, type_="foreignkey")
    op.drop_column(TABLE, "managed_gitlab_product_id")
    op.create_check_constraint("ck_service_delegation_source", TABLE, "(credential_id IS NOT NULL) != (installation_id IS NOT NULL)")
