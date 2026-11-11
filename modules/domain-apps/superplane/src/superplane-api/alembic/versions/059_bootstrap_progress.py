"""Keep bootstrap observations separate from immutable cleanup evidence."""

import sqlalchemy as sa
from alembic import op

revision = "059_bootstrap_progress"
down_revision = "058_interrupted_planning"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "workspace_bootstrap_authority",
        sa.Column("observation_json", sa.Text(), nullable=False, server_default="{}"),
    )
    op.create_check_constraint(
        "bootstrap_observation_object",
        "workspace_bootstrap_authority",
        "jsonb_typeof(observation_json::jsonb) = 'object' AND octet_length(observation_json) <= 65536",
    )


def downgrade():
    op.drop_constraint(
        "bootstrap_observation_object", "workspace_bootstrap_authority", type_="check"
    )
    op.drop_column("workspace_bootstrap_authority", "observation_json")
