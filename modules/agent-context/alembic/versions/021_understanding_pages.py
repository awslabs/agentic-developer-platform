"""Stage bounded architecture pages before atomically publishing their records."""

from alembic import op

revision = "021_understanding_pages"
down_revision = "020_product_context_config"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""ALTER TABLE understanding_publications
        DROP CONSTRAINT understanding_publications_state_check,
        ADD CONSTRAINT understanding_publications_state_check
          CHECK (state IN ('staging', 'current', 'superseded', 'revoked')),
        ADD COLUMN staging_manifest jsonb
          CHECK (staging_manifest IS NULL OR jsonb_typeof(staging_manifest)='object')""")
    # PostgreSQL truncates the original generated long unique-constraint name.
    # Select exactly that table's one canonical source-identity constraint.
    op.execute("""DO $$ DECLARE constraint_name text; BEGIN
      SELECT conname INTO STRICT constraint_name FROM pg_constraint
      WHERE conrelid='understanding_publications'::regclass AND contype='u';
      EXECUTE format('ALTER TABLE understanding_publications DROP CONSTRAINT %I', constraint_name);
    END $$""")
    op.execute("""CREATE UNIQUE INDEX uq_understanding_published_identity
        ON understanding_publications (tenant_id, product_id, source_key, binding_generation,
          source_revision, source_hash, producer, producer_version, configuration_revision)
        WHERE state!='staging'""")
    op.execute("""CREATE UNIQUE INDEX uq_understanding_staging_attempt
        ON understanding_publications (asset_id, attempt_id, producer)
        WHERE state='staging'""")
    op.execute("""CREATE TABLE understanding_publication_pages (
        publication_id uuid NOT NULL REFERENCES understanding_publications(id),
        page_index integer NOT NULL CHECK (page_index >= 0 AND page_index < 512),
        sha256 text NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
        record_count integer NOT NULL CHECK (record_count BETWEEN 1 AND 2048),
        byte_count integer NOT NULL CHECK (byte_count BETWEEN 1 AND 4194304),
        created_at timestamptz NOT NULL DEFAULT NOW(),
        PRIMARY KEY (publication_id, page_index))""")
    op.execute("""CREATE INDEX ix_understanding_edges_from
        ON understanding_records (publication_id, from_id) WHERE kind='edge'""")
    op.execute("""CREATE INDEX ix_understanding_edges_to
        ON understanding_records (publication_id, to_id) WHERE kind='edge'""")
    op.execute("""CREATE INDEX ix_understanding_file
        ON understanding_records (publication_id, (payload->>'file'))""")


def downgrade():
    raise RuntimeError(
        "Retain staged and published Product evidence; downgrade requires an explicit migration"
    )
