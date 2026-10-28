CREATE SCHEMA IF NOT EXISTS devlake_meta;
REVOKE ALL ON SCHEMA devlake_meta FROM PUBLIC;

SELECT pg_advisory_xact_lock(hashtextextended(:'cell_id' || ':' || :'db_resource_id', 0));

DO $gate$ BEGIN
    RAISE EXCEPTION 'migration_required: pinned raw/tool/domain tables, cell grants and generation guards are not provisioned';
END $gate$;

CREATE TABLE IF NOT EXISTS devlake_meta.schema_receipts (
    cell_id text NOT NULL,
    db_resource_id text NOT NULL,
    schema_version integer NOT NULL,
    manifest_sha256 char(64) NOT NULL,
    status text NOT NULL CHECK (status IN ('applied', 'retired')),
    applied_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (cell_id, db_resource_id, schema_version)
);
REVOKE ALL ON devlake_meta.schema_receipts FROM PUBLIC;

CREATE OR REPLACE FUNCTION devlake_meta.require_compatible_schema(
    expected_cell text, expected_resource text, expected_digest char(64)
) RETURNS void LANGUAGE plpgsql SET search_path = pg_catalog, devlake_meta AS $function$
BEGIN
    IF EXISTS (
        SELECT 1 FROM devlake_meta.schema_receipts
        WHERE cell_id = expected_cell AND db_resource_id = expected_resource
          AND manifest_sha256 <> expected_digest
    ) THEN
        RAISE EXCEPTION 'incompatible schema receipt' USING ERRCODE = '55000';
    END IF;
END;
$function$;
REVOKE ALL ON FUNCTION devlake_meta.require_compatible_schema(text, text, char(64)) FROM PUBLIC;
SELECT devlake_meta.require_compatible_schema(:'cell_id', :'db_resource_id', :'manifest_sha256');

CREATE TABLE IF NOT EXISTS devlake_meta.collection_generations (
    cell_id text PRIMARY KEY,
    generation bigint NOT NULL CHECK (generation > 0),
    state text NOT NULL CHECK (state IN ('collecting', 'sealed', 'cancelled')),
    updated_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON devlake_meta.collection_generations FROM PUBLIC;

CREATE OR REPLACE FUNCTION devlake_meta.require_current_generation()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, devlake_meta AS $function$
DECLARE
    requested_cell text := current_setting('devlake.cell_id', true);
    requested_generation text := current_setting('devlake.generation', true);
BEGIN
    IF requested_cell IS NULL OR requested_cell = '' OR
       requested_generation IS NULL OR requested_generation !~ '^[1-9][0-9]*$' THEN
        RAISE EXCEPTION 'collection generation is missing' USING ERRCODE = '42501';
    END IF;
    PERFORM 1 FROM devlake_meta.collection_generations
    WHERE cell_id = requested_cell AND generation = requested_generation::bigint
      AND state = 'collecting' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'collection generation is inactive' USING ERRCODE = '42501';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$function$;
REVOKE ALL ON FUNCTION devlake_meta.require_current_generation() FROM PUBLIC;

CREATE TABLE IF NOT EXISTS devlake_meta.collection_batch_manifests (
    batch_id uuid PRIMARY KEY,
    cell_id text NOT NULL,
    generation bigint NOT NULL,
    item_count bigint NOT NULL CHECK (item_count >= 0),
    content_digest bytea NOT NULL,
    sealed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS devlake_meta.collection_batch_items (
    batch_id uuid NOT NULL REFERENCES devlake_meta.collection_batch_manifests(batch_id),
    item_key text NOT NULL,
    native_payload bytea NOT NULL,
    payload_digest bytea NOT NULL,
    PRIMARY KEY (batch_id, item_key)
);
REVOKE ALL ON devlake_meta.collection_batch_manifests, devlake_meta.collection_batch_items FROM PUBLIC;

INSERT INTO devlake_meta.schema_receipts (
    cell_id, db_resource_id, schema_version, manifest_sha256, status
) VALUES (:'cell_id', :'db_resource_id', 2, :'manifest_sha256', 'applied')
ON CONFLICT (cell_id, db_resource_id, schema_version) DO UPDATE
SET applied_at = EXCLUDED.applied_at
WHERE devlake_meta.schema_receipts.manifest_sha256 = EXCLUDED.manifest_sha256
  AND devlake_meta.schema_receipts.status = 'applied';
