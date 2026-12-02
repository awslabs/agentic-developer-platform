"""Install editable release setup drafts on the Gateway lineage."""

revision = "205_l5_setup_autofill"
down_revision = "204_merge_native_collection"
branch_labels = None
depends_on = None


def upgrade():
    from l5_services.migrations.versions import l5_setup_autofill

    l5_setup_autofill.upgrade()


def downgrade():
    from l5_services.migrations.versions import l5_setup_autofill

    l5_setup_autofill.downgrade()
