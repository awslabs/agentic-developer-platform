"""Serve the bounded Product map directly from its ordered publication index."""

from alembic import op

revision = "022_product_map_window"
down_revision = "021_understanding_pages"
branch_labels = None
depends_on = None


def upgrade():
    # Match product_map.map_record_window's ordering. Without this index even
    # LIMIT 2049 scans/detoasts/sorts the entire large repository publication.
    # Concurrent creation leaves ingestion and reads available during upgrades.
    with op.get_context().autocommit_block():
        op.execute("""CREATE INDEX CONCURRENTLY ix_understanding_map_window
            ON understanding_records (
                publication_id,
                ((kind='edge' AND relation_type='calls')) DESC NULLS LAST,
                (CASE WHEN payload->>'type'='file' THEN 0 ELSE 1 END),
                (payload->>'file'), record_id)
            WHERE kind!='annotation'""")


def downgrade():
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY ix_understanding_map_window")
