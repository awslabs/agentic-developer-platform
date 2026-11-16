"""Reference an existing Product GitLab home without creating a vault credential."""

import sqlalchemy as sa

from alembic import op

revision = "195_managed_gitlab_sources"
down_revision = "194_gpt61_sol_terra_pricing"
branch_labels = None
depends_on = None

TABLE = "product_source_bindings"
EXACTLY_ONE = (
    "(CASE WHEN installation_id IS NOT NULL THEN 1 ELSE 0 END + "
    "CASE WHEN credential_id IS NOT NULL THEN 1 ELSE 0 END + "
    "CASE WHEN managed_gitlab_product_id IS NOT NULL THEN 1 ELSE 0 END) = 1"
)


def upgrade():
    checks = sa.inspect(op.get_bind()).get_check_constraints(TABLE)
    previous = [c for c in checks if "installation_id" in c["sqltext"] and "credential_id" in c["sqltext"]]
    if len(previous) != 1:
        raise RuntimeError("Expected one source connection constraint")
    op.add_column(TABLE, sa.Column("managed_gitlab_product_id", sa.String(36), nullable=True))
    op.create_foreign_key(
        "fk_source_binding_gitlab_home",
        TABLE,
        "product_gitlab_homes",
        ["tenant_id", "managed_gitlab_product_id"],
        ["tenant_id", "product_id"],
    )
    op.drop_constraint(previous[0]["name"], TABLE, type_="check")
    op.create_check_constraint("ck_source_binding_connection", TABLE, EXACTLY_ONE)
    op.create_check_constraint(
        "ck_source_binding_managed_gitlab",
        TABLE,
        "managed_gitlab_product_id IS NULL OR (provider = 'gitlab' AND kind = 'repository')",
    )


def downgrade():
    if op.get_bind().execute(sa.text(f"SELECT 1 FROM {TABLE} WHERE managed_gitlab_product_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Managed GitLab source history exists; refusing a rollback that would discard it")
    op.drop_constraint("ck_source_binding_connection", TABLE, type_="check")
    op.drop_constraint("ck_source_binding_managed_gitlab", TABLE, type_="check")
    op.drop_constraint("fk_source_binding_gitlab_home", TABLE, type_="foreignkey")
    op.drop_column(TABLE, "managed_gitlab_product_id")
    op.create_check_constraint("ck_source_binding_connection", TABLE, "(installation_id IS NOT NULL) != (credential_id IS NOT NULL)")
