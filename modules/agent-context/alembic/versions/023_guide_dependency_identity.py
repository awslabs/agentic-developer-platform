"""Retain separate immutable guide publications when their structure input changes."""

from alembic import op

revision = "023_guide_dependency_identity"
down_revision = "022_product_map_window"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""ALTER TABLE understanding_publications
        ADD COLUMN dependencies jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(dependencies)='object')""")
    op.execute("""DO $$ BEGIN
        IF EXISTS (
            SELECT p.id FROM understanding_publications p
            JOIN understanding_records r ON r.publication_id=p.id AND r.kind='item'
            WHERE p.producer='documentation'
            GROUP BY p.id
            HAVING COUNT(DISTINCT COALESCE(r.payload->'dependencies', '{}'::jsonb)) > 1
        ) THEN
            RAISE EXCEPTION 'Guide records disagree on their publication dependencies';
        END IF;
    END $$""")
    op.execute("""UPDATE understanding_publications p SET dependencies=(
        SELECT COALESCE(r.payload->'dependencies', '{}'::jsonb)
        FROM understanding_records r WHERE r.publication_id=p.id AND r.kind='item' LIMIT 1)
        WHERE p.producer='documentation' AND EXISTS (
            SELECT 1 FROM understanding_records r WHERE r.publication_id=p.id AND r.kind='item')""")
    op.execute("DROP INDEX uq_understanding_published_identity")
    op.execute("""CREATE UNIQUE INDEX uq_understanding_published_identity
        ON understanding_publications (tenant_id, product_id, source_key, binding_generation,
          source_revision, source_hash, producer, producer_version, configuration_revision, dependencies)
        WHERE state!='staging'""")


def downgrade():
    raise RuntimeError("Retain immutable guide dependency revisions; do not collapse their identities")
