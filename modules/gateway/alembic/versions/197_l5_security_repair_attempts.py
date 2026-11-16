"""Install linked Continuum repair attempts on the Gateway lineage."""

revision = "197_l5_security_repair_attempts"
down_revision = "196_accounting_gap_resolution"
branch_labels = None
depends_on = None


def upgrade():
    from l5_services.migrations.versions import l5_security_repair_attempts

    l5_security_repair_attempts.upgrade()


def downgrade():
    from l5_services.migrations.versions import l5_security_repair_attempts

    l5_security_repair_attempts.downgrade()
