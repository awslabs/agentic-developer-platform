"""Retain native collection exclusions for attribution readback."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "l5_wa_collection_exclusions"
down_revision = "l5_wa_collection_details"
branch_labels = None
depends_on = None


def upgrade():
    payload = sa.JSON().with_variant(JSONB(), "postgresql")
    op.add_column("l5_service_generation_collections", sa.Column(
        "excluded", payload, nullable=False, server_default="[]"))


def downgrade():
    op.drop_column("l5_service_generation_collections", "excluded")
