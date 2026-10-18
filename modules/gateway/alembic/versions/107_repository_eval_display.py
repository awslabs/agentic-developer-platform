"""Add bounded repository refusal display without changing live V1 indexes.

Number 106 is reserved by the independently prepared OAuth scope migration.
This branch depends on the current main head; reconcile heads at integration.
"""

from importlib.resources import files

import sqlalchemy as sa

from alembic import op

revision = "107_repository_eval_display"
down_revision = "105_flow_cost_covering"
branch_labels = None
depends_on = None

CATEGORY = "adp_decision_category_v2(kind, actor_id, actor_kind, reason, rejection_reason)"
INDEXES = {"ix_decision_display_category_v2": (CATEGORY, f"{CATEGORY} IS NOT NULL")}


def _index(*, drop=False):
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '1s'")
        op.execute("SET statement_timeout = '5min'")
        try:
            for name, (expression, predicate) in INDEXES.items():
                valid = op.get_bind().scalar(sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"), {"name": name})
                if drop or valid is False:
                    op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')
                if not drop and valid is not True:
                    op.execute(f'''CREATE INDEX CONCURRENTLY "{name}" ON orchestration_decisions
                        (org_id, flow_id, node_id, ({expression}), created_at DESC, id COLLATE "C" DESC)
                        WHERE {predicate}''')
        finally:
            op.execute("RESET lock_timeout")
            op.execute("RESET statement_timeout")


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    source = files("src.orchestration").joinpath("decision_repository_projection.sql").read_text()
    op.get_bind().exec_driver_sql(source)
    _index()


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    _index(drop=True)
    op.execute("DROP FUNCTION IF EXISTS adp_decision_category_v2(text, text, text, text, text)")
