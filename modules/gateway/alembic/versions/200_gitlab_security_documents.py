"""Allow pinned documents from existing managed GitLab Product homes."""

import sqlalchemy as sa

from alembic import op

revision = "200_gitlab_security_documents"
down_revision = "199_oauth_display_metadata"
branch_labels = None
depends_on = None

TABLE = "product_source_bindings"
CONSTRAINT = "ck_source_binding_managed_gitlab"


def upgrade():
    op.drop_constraint(CONSTRAINT, TABLE, type_="check")
    op.create_check_constraint(
        CONSTRAINT,
        TABLE,
        "managed_gitlab_product_id IS NULL OR (provider = 'gitlab' AND kind IN ('repository', 'document'))",
    )


def downgrade():
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM product_source_bindings WHERE managed_gitlab_product_id IS NOT NULL AND kind = 'document' LIMIT 1"))
        .first()
    ):
        raise RuntimeError("Managed GitLab document history exists; retain the expanded schema during rollback")
    op.drop_constraint(CONSTRAINT, TABLE, type_="check")
    op.create_check_constraint(CONSTRAINT, TABLE, "managed_gitlab_product_id IS NULL OR (provider = 'gitlab' AND kind = 'repository')")
