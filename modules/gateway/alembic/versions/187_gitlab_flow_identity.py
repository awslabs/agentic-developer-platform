"""Qualify delivery ownership by provider and instance without rewriting plans."""

import sqlalchemy as sa

from alembic import op

revision = "187_gitlab_flow_identity"
down_revision = "186_join_campaign_smart"
branch_labels = None
depends_on = None

TABLES = (
    "orchestration_work_claims",
    "orchestration_pr_bindings",
    "orchestration_completion_intents",
    "orchestration_tracker_publications",
    "orchestration_amendment_issue_bindings",
    "orchestration_run_reports",
)
INDEXES = (
    (TABLES[0], "uq_orchestration_work_claims_binding", ["provider_repository_id", "issue_number"], False),
    (TABLES[1], "uq_orchestration_pr_bindings_pr", ["provider_repository_id", "provider_pr_node_id"], False),
    (TABLES[4], "uq_orchestration_amendment_issue_bindings_identity", ["repository", "proposal_identity"], False),
    (TABLES[4], "uq_orchestration_amendment_issue_bindings_repo_id", ["provider_repository_id", "proposal_identity"], True),
)
INSTALLATIONS = ((TABLES[1], sa.BigInteger()), (TABLES[3], sa.Integer()), (TABLES[5], sa.Integer()))


def indexes(*, qualified):
    for table, name, columns, partial in INDEXES:
        op.drop_index(name, table_name=table)
        scope = ["org_id", "provider", "provider_instance"] if qualified else ["org_id"]
        options = (
            {"postgresql_where": sa.text("provider_repository_id IS NOT NULL"), "sqlite_where": sa.text("provider_repository_id IS NOT NULL")}
            if partial
            else {}
        )
        op.create_index(name, table, [*scope, *columns], unique=True, **options)


def upgrade():
    for table in TABLES:
        op.add_column(table, sa.Column("provider", sa.String(16), nullable=False, server_default="github"))
        op.add_column(table, sa.Column("provider_instance", sa.String(512), nullable=False, server_default="https://github.com"))
    indexes(qualified=True)
    for table, kind in INSTALLATIONS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column("installation_id", existing_type=kind, nullable=True)


def downgrade():
    # Returning to a GitHub-only schema cannot discard or reinterpret GitLab work.
    for table in TABLES:
        if (
            op.get_bind()
            .execute(sa.text(f"SELECT 1 FROM {table} WHERE provider <> 'github' OR provider_instance <> 'https://github.com' LIMIT 1"))
            .first()
        ):
            raise RuntimeError("GitLab delivery records require retention before downgrade")
    for table, kind in INSTALLATIONS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column("installation_id", existing_type=kind, nullable=False)
    indexes(qualified=False)
    for table in reversed(TABLES):
        op.drop_column(table, "provider_instance")
        op.drop_column(table, "provider")
