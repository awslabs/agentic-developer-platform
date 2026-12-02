"""Record why a Dev Box event happened, so a refused Crew checkpoint can reach its owner.

Revision ID: 192_dev_box_event_detail
Revises: 191_l5_security_remediation

``dev_box_events`` carried the outcome and nothing else, so a ``pre_stop_checkpoint_failed`` row
said "a capture failed" and only the controller pod log said why. The owner's box recorded 33
consecutive refusals between 2026-11-06 and 2026-11-10 ("Crew home exceeds the checkpoint size
bound") and no surface could name the reason. ``detail`` is a short, secret-free refusal class
written by the controller and read by GET /cloud-desktops.
"""

import sqlalchemy as sa

from alembic import op

revision = "192_dev_box_event_detail"
down_revision = "191_l5_security_remediation"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dev_box_events", sa.Column("detail", sa.String(200), nullable=True))


def downgrade():
    op.drop_column("dev_box_events", "detail")
