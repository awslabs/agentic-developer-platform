"""Install retained Continuum remediation receipts on the Gateway lineage."""

revision = "191_l5_security_remediation"
down_revision = "190_gitlab_automation"
branch_labels = None
depends_on = None


def upgrade():
    from l5_services.migrations.versions import l5_security_remediation

    l5_security_remediation.upgrade()


def downgrade():
    raise RuntimeError("Retain reviewed Continuum remediation receipts during application rollback.")
