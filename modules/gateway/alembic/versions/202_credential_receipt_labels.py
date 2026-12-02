"""Release shared credential labels after completed deletion without erasing history."""

import sqlalchemy as sa

from alembic import op

revision = "202_credential_receipt_labels"
down_revision = "201_credential_deletion_receipt"
branch_labels = None
depends_on = None

_OWNERS = ("team_id", "domain_app_id")


def upgrade():
    for owner in _OWNERS:
        name = f"uq_user_credentials_{owner.removesuffix('_id')}_service_label"
        op.drop_index(name, table_name="user_credentials")
        predicate = sa.text(f"{owner} IS NOT NULL AND deletion_completed_at IS NULL")
        op.create_index(
            name,
            "user_credentials",
            [owner, "service", "label"],
            unique=True,
            postgresql_where=predicate,
            sqlite_where=predicate,
        )


def downgrade():
    bind = op.get_bind()
    for owner in _OWNERS:
        duplicates = bind.execute(
            sa.text(f"SELECT 1 FROM user_credentials WHERE {owner} IS NOT NULL GROUP BY {owner}, service, label HAVING count(*) > 1 LIMIT 1")
        ).first()
        if duplicates:
            raise RuntimeError("Shared credential labels have been reused; reconcile retained receipts before downgrading.")
    for owner in _OWNERS:
        name = f"uq_user_credentials_{owner.removesuffix('_id')}_service_label"
        op.drop_index(name, table_name="user_credentials")
        predicate = {"postgresql_where": sa.text(f"{owner} IS NOT NULL")} if bind.dialect.name == "postgresql" else {}
        op.create_index(name, "user_credentials", [owner, "service", "label"], unique=True, **predicate)
