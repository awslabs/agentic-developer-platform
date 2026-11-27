"""Allow an owner to prepare one GitLab bot without enrolling its webhook."""

import sqlalchemy as sa

from alembic import op

revision = "205_gitlab_credential_prepare"
down_revision = "204_merge_native_collection"
branch_labels = None
depends_on = None

TABLE = "product_gitlab_automation"
CHECK = "ck_gitlab_credential_preparation_inert"


def upgrade():
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("credential_preparation_project_id", sa.BigInteger(), nullable=True))
        batch.create_check_constraint(
            CHECK, "credential_preparation_project_id IS NULL OR (credential_preparation_project_id > 0 AND NOT enabled)"
        )


def downgrade():
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {TABLE} WHERE credential_preparation_project_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("GitLab credential preparation exists; refusing to discard its ownership intent")
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_constraint(CHECK, type_="check")
        batch.drop_column("credential_preparation_project_id")
