"""Qualified Product understanding publications and typed records.

Revision ID: 019_product_understanding
Revises: 018_product_context_storage
"""

from alembic import op

revision = "019_product_understanding"
down_revision = "018_product_context_storage"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""ALTER TABLE knowledge_assets
        ADD CONSTRAINT uq_understanding_asset_scope UNIQUE (id, tenant_id, product_id)""")
    op.execute("""CREATE TABLE understanding_publications (
        id uuid PRIMARY KEY,
        tenant_id text NOT NULL,
        product_id text NOT NULL,
        asset_id uuid,
        l5_record_key varchar(256) REFERENCES l5_contribution_records(record_key),
        source_key text GENERATED ALWAYS AS (COALESCE(asset_id::text, l5_record_key)) STORED,
        binding_generation bigint NOT NULL CHECK (binding_generation > 0),
        source_revision text NOT NULL CHECK (source_revision <> ''),
        source_hash text NOT NULL CHECK (source_hash ~ '^[a-f0-9]{64}$'),
        producer text NOT NULL CHECK (producer <> ''),
        producer_version text NOT NULL CHECK (producer_version <> ''),
        configuration_revision bigint NOT NULL CHECK (configuration_revision > 0),
        attempt_id uuid NOT NULL,
        state text NOT NULL CHECK (state IN ('current', 'superseded', 'revoked')),
        artifact_manifest jsonb NOT NULL CHECK (jsonb_typeof(artifact_manifest) = 'array'),
        created_at timestamptz NOT NULL DEFAULT NOW(),
        updated_at timestamptz NOT NULL DEFAULT NOW(),
        CHECK ((asset_id IS NULL) <> (l5_record_key IS NULL)),
        FOREIGN KEY (asset_id, tenant_id, product_id)
            REFERENCES knowledge_assets(id, tenant_id, product_id),
        UNIQUE (tenant_id, product_id, source_key, binding_generation,
                source_revision, source_hash, producer, producer_version, configuration_revision)
    )""")
    op.execute("""CREATE UNIQUE INDEX uq_understanding_current_source
        ON understanding_publications (tenant_id, product_id, source_key, producer)
        WHERE state = 'current'""")
    op.execute("""CREATE INDEX ix_understanding_publications_scope
        ON understanding_publications (tenant_id, product_id, created_at DESC)""")
    op.execute("""CREATE TABLE understanding_records (
        publication_id uuid NOT NULL REFERENCES understanding_publications(id),
        record_id text NOT NULL CHECK (record_id <> ''),
        kind text NOT NULL CHECK (kind IN ('snapshot', 'entity', 'edge', 'item', 'annotation')),
        record_revision bigint NOT NULL CHECK (record_revision > 0),
        native_ref jsonb NOT NULL CHECK (jsonb_typeof(native_ref) = 'object'),
        payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
        evidence_refs jsonb NOT NULL CHECK (jsonb_typeof(evidence_refs) = 'array'),
        origin text NOT NULL CHECK (origin IN ('extracted', 'documented', 'inferred', 'observed')),
        coverage jsonb NOT NULL CHECK (jsonb_typeof(coverage) = 'object'),
        from_id text, to_id text, relation_type text,
        actor_id text, expected_revision bigint, original_record_id text,
        created_at timestamptz NOT NULL DEFAULT NOW(),
        PRIMARY KEY (publication_id, record_id),
        CHECK ((kind = 'edge') =
            (from_id IS NOT NULL AND to_id IS NOT NULL AND relation_type IS NOT NULL)),
        CHECK (kind = 'annotation' OR
            (actor_id IS NULL AND expected_revision IS NULL AND original_record_id IS NULL)),
        CHECK (kind <> 'annotation' OR
            (actor_id IS NOT NULL AND expected_revision IS NOT NULL AND original_record_id IS NOT NULL))
    )""")
    op.execute("""CREATE INDEX ix_understanding_records_kind
        ON understanding_records (publication_id, kind)""")
    op.execute("""CREATE INDEX ix_understanding_records_original
        ON understanding_records (publication_id, original_record_id)
        WHERE kind = 'annotation'""")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM understanding_publications) THEN
            RAISE EXCEPTION 'Retain Product understanding and immutable evidence';
        END IF;
    END $$""")
    op.execute("DROP TABLE understanding_records")
    op.execute("DROP TABLE understanding_publications")
    op.execute("ALTER TABLE knowledge_assets DROP CONSTRAINT uq_understanding_asset_scope")
