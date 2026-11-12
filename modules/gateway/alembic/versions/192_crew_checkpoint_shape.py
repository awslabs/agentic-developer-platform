"""Record the archive shape that decides whether a checkpoint may be a restore source."""

import sqlalchemy as sa

from alembic import op

revision = "192_crew_checkpoint_shape"
down_revision = "191_l5_security_remediation"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("crew_checkpoints", sa.Column("file_count", sa.Integer()))
    op.add_column("crew_checkpoints", sa.Column("user_state_files", sa.Integer()))


def downgrade():
    op.drop_column("crew_checkpoints", "user_state_files")
    op.drop_column("crew_checkpoints", "file_count")
