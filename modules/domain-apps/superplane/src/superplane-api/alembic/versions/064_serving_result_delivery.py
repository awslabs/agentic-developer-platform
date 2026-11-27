"""Retain originating-run publication state with verified inference results."""

from alembic import op

revision = "064_serving_result_delivery"
down_revision = "063_hybrid_node_command"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE controller_operation_reports (
        operation_id varchar(255) PRIMARY KEY,
        org_id uuid NOT NULL REFERENCES organizations(id),
        workspace_id uuid NOT NULL REFERENCES workspaces(id),
        plan_digest varchar(64) NOT NULL,
        product_run_id varchar(255) NOT NULL,
        delivery_target_json text,
        delivery_pending_json text,
        delivery_receipt_json text,
        delivery_attempts integer NOT NULL DEFAULT 0,
        delivery_error varchar(80),
        delivery_after timestamptz NOT NULL DEFAULT now()
    )""")
    op.execute("""ALTER TABLE controller_serving_results
        ADD COLUMN product_run_id varchar(255),
        ADD COLUMN delivery_target_json text,
        ADD COLUMN delivery_pending_json text,
        ADD COLUMN delivery_receipt_json text,
        ADD COLUMN delivery_attempts integer NOT NULL DEFAULT 0,
        ADD COLUMN delivery_error varchar(80),
        ADD COLUMN delivery_after timestamptz NOT NULL DEFAULT now()""")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM controller_operation_reports) THEN
            RAISE EXCEPTION 'operation publication evidence must be preserved before rollback';
        END IF;
    END; $$""")
    op.execute("DROP TABLE controller_operation_reports")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM controller_serving_results WHERE product_run_id IS NOT NULL) THEN
            RAISE EXCEPTION 'serving publication evidence must be preserved before rollback';
        END IF;
    END; $$""")
    op.execute("""ALTER TABLE controller_serving_results
        DROP COLUMN delivery_after, DROP COLUMN delivery_error,
        DROP COLUMN delivery_attempts, DROP COLUMN delivery_receipt_json,
        DROP COLUMN delivery_pending_json,
        DROP COLUMN delivery_target_json, DROP COLUMN product_run_id""")
