"""Allow protected hybrid commands in the existing original-instance journal."""

from alembic import op

revision = "063_hybrid_node_command"
down_revision = "062_hybrid_activation_journal"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""ALTER TABLE controller_node_commands
        DROP CONSTRAINT controller_node_commands_purpose_check,
        ADD CONSTRAINT controller_node_commands_purpose_check
        CHECK (purpose IN ('node-bootstrap','node-api-dns-tls','hybrid-bootstrap'))""")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM controller_node_commands WHERE purpose='hybrid-bootstrap') THEN
            RAISE EXCEPTION 'hybrid command evidence must be preserved before rollback';
        END IF;
    END; $$""")
    op.execute("""ALTER TABLE controller_node_commands
        DROP CONSTRAINT controller_node_commands_purpose_check,
        ADD CONSTRAINT controller_node_commands_purpose_check
        CHECK (purpose IN ('node-bootstrap','node-api-dns-tls'))""")
