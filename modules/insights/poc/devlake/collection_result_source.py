"""Read a collection receipt and its sealed batch through separate authorities."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import migration_receipt
import native_source
import publish
from provider_profile_source import private_json


SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
BATCH = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
MAX_READBACK = 32768

QUERY = """
WITH sealed AS (
    SELECT batch_id, cell_id, generation, item_count, octet_length(manifest_payload) AS manifest_bytes,
           convert_from(manifest_payload, 'UTF8')::jsonb AS manifest,
           encode(sha256(manifest_payload), 'hex') AS calculated_digest,
           encode(content_digest, 'hex') AS stored_digest
    FROM devlake_meta.collection_batch_manifests
    WHERE cell_id = :'cell' AND batch_id = :'batch'::uuid
), expected AS (
    SELECT entry.value->'Key' AS item_key, entry.value->>'SHA256' AS item_digest
    FROM sealed, jsonb_array_elements(sealed.manifest->'ItemDigests') AS entry(value)
), verified AS (
    SELECT count(DISTINCT item.item_key) AS actual_items,
           coalesce(bool_and((
               item.item_key IS NOT NULL AND expected.item_key IS NOT NULL
               AND expected.item_digest IS NOT NULL
               AND encode(sha256(item.item_payload), 'hex') = encode(item.payload_digest, 'hex')
               AND (convert_from(item.item_payload, 'UTF8')::jsonb->'Key')::text = item.item_key
               AND expected.item_digest = encode(sha256(item.item_payload), 'hex')
           ) IS TRUE) FILTER (WHERE item.item_key IS NOT NULL OR expected.item_key IS NOT NULL), true)
           AND (SELECT count(*) = count(DISTINCT item_key) FROM expected) AS items_intact
    FROM sealed LEFT JOIN devlake_meta.collection_batch_items AS item ON item.batch_id = sealed.batch_id
                FULL JOIN expected ON expected.item_key = item.item_key::jsonb
), cell_manifests AS (
    SELECT count(*) AS batches, coalesce(sum(octet_length(manifest_payload)), 0) AS bytes
    FROM devlake_meta.collection_batch_manifests WHERE cell_id = :'cell'
), cell_items AS (
    SELECT coalesce(sum(octet_length(item.item_payload) + octet_length(item.native_payload)
                        + octet_length(item.normalized_payload)), 0) AS bytes
    FROM devlake_meta.collection_batch_items AS item
    JOIN devlake_meta.collection_batch_manifests AS manifest ON manifest.batch_id = item.batch_id
    WHERE manifest.cell_id = :'cell'
)
SELECT json_build_object(
    'batch_id', sealed.batch_id, 'cell_id', sealed.cell_id, 'generation', sealed.generation,
    'item_count', sealed.item_count, 'calculated_digest', sealed.calculated_digest,
    'stored_digest', sealed.stored_digest, 'manifest_batch_id', sealed.manifest->>'BatchID',
    'manifest_cell_id', sealed.manifest->>'CellID', 'manifest_generation', sealed.manifest->'Generation',
    'manifest_items', jsonb_array_length(sealed.manifest->'ItemDigests'),
    'source_keys', sealed.manifest->'SourceKeys', 'source_bindings', sealed.manifest->'SourceBindings',
    'actual_items', verified.actual_items, 'items_intact', verified.items_intact,
    'manifest_bytes', sealed.manifest_bytes, 'sealed_batch_count', cell_manifests.batches,
    'sealed_payload_bytes', cell_manifests.bytes + cell_items.bytes
) FROM sealed CROSS JOIN verified CROSS JOIN cell_manifests CROSS JOIN cell_items;
"""


STORAGE_QUERY = """
SELECT json_build_object(
    'database', current_database(), 'reader', current_user,
    'physical_bytes', pg_database_size(current_database()),
    'cell_receipt', (SELECT count(*) = 1 AND bool_and(
        cell_id = :'cell' AND db_resource_id = :'resource' AND status = 'applied')
        FROM devlake_meta.schema_receipts)
);
"""


def read_batch(database, batch_id, broker=publish.broker, execute=subprocess.run):
    if not isinstance(batch_id, str) or not BATCH.fullmatch(batch_id):
        raise ValueError("selected reader, cell or batch differs")
    return _read_query(database, QUERY, broker, execute, batch_id=batch_id)


def read_storage(database, broker=publish.broker, execute=subprocess.run):
    result = _read_query(database, STORAGE_QUERY, broker, execute)
    if (result.get("database") != database["database"] or
            result.get("reader") != database["username"] or
            result.get("cell_receipt") is not True or
            type(result.get("physical_bytes")) is not int or result["physical_bytes"] < 0):
        raise ValueError("selected cell physical database readback differs")
    return result["physical_bytes"]


def storage_target(database):
    fields = ("host", "database", "cell", "resource_id", "account", "region", "username", "role")
    if not isinstance(database, dict) or any(not isinstance(database.get(field), str) or not database[field]
                                             for field in fields):
        raise ValueError("selected cell storage target is incomplete")
    selected = {field: database[field] for field in fields}
    return hashlib.sha256(json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def observe_storage(database, revision, read=read_storage, clock=lambda: datetime.now(timezone.utc)):
    if not isinstance(revision, str) or not SHA.fullmatch(revision):
        raise ValueError("selected cell storage source revision is incomplete")
    target = storage_target(database)
    measured_at = clock()
    if measured_at.tzinfo is None or measured_at > datetime.now(timezone.utc):
        raise ValueError("selected cell storage observation time is invalid")
    physical_bytes = read(database)
    if type(physical_bytes) is not int or physical_bytes < 0:
        raise ValueError("selected cell physical database readback differs")
    return {"scope": "independent-physical-database-storage", "source_revision": revision,
            "target_sha256": target, "observed_at": measured_at.isoformat(), "physical_bytes": physical_bytes}


def database_selection(database):
    required = ("host", "database", "cell", "resource_id", "username", "writer_username", "ca_path",
                "region", "account", "role", "worker_role", "label")
    if not isinstance(database, dict) or any(not isinstance(database.get(key), str) or not database[key] for key in required):
        raise ValueError("selected reader and cell are required")
    if (not migration_receipt.HOST.fullmatch(database["host"]) or
            not all(migration_receipt.IDENTIFIER.fullmatch(database[key]) for key in ("database", "cell")) or
            not migration_receipt.RESOURCE_ID.fullmatch(database["resource_id"]) or
            not all(migration_receipt.ROLE.fullmatch(database[key]) for key in
                    ("username", "writer_username", "role", "worker_role")) or
            database["username"] == database["writer_username"] or database["role"] == database["worker_role"] or
            not re.fullmatch(r"[0-9]{12}", database["account"]) or
            not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", database["region"]) or
            not Path(database["ca_path"]).is_file()):
        raise ValueError("selected reader, cell or batch differs")


def _read_query(database, query, broker, execute, batch_id=None):
    database_selection(database)
    try:
        identity = json.loads(broker(database["label"], "aws", "sts", "get-caller-identity", "--output", "json"))
    except (TypeError, ValueError) as error:
        raise ValueError("selected reader identity is unavailable") from error
    account = database["account"]
    if (not isinstance(identity, dict) or identity.get("Account") != account or
            not isinstance(identity.get("Arn"), str) or
            not identity["Arn"].startswith(f"arn:aws:sts::{account}:assumed-role/{database['role']}/")):
        raise ValueError("selected reader account or role differs")
    token = broker(database["label"], "aws", "rds", "generate-db-auth-token", "--hostname", database["host"],
                   "--port", "5432", "--username", database["username"], "--region", database["region"])
    if not isinstance(token, str) or not token:
        raise ValueError("selected reader token is unavailable")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    environment.update(PGPASSWORD=token, PGSSLMODE="verify-full", PGSSLROOTCERT=database["ca_path"],
                       PGOPTIONS="-c statement_timeout=15000 -c default_transaction_read_only=on")
    try:
        completed = execute(
            ["psql", "-X", "-w", "-A", "-t", "-q", "--set=ON_ERROR_STOP=1",
             "--set=cell=" + database["cell"], "--set=resource=" + database["resource_id"]] +
            (["--set=batch=" + batch_id] if batch_id is not None else []) + [
             "--host", database["host"], "--port", "5432", "--username", database["username"],
             "--dbname", database["database"], "--file", "-"],
            env=environment, input=query.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=30,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
        raise ValueError("independent sealed readback failed") from error
    raw = completed.stdout
    if not isinstance(raw, bytes) or len(raw) > MAX_READBACK or len(raw.splitlines()) != 1:
        raise ValueError("independent sealed readback is missing or unbounded")
    try:
        result = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("independent sealed readback is invalid") from error
    if not isinstance(result, dict):
        raise ValueError("independent sealed readback is invalid")
    return result


def selection(config, revision):
    job = config.get("job") if isinstance(config, dict) else None
    database = config.get("database") if isinstance(config, dict) else None
    if (not isinstance(config, dict) or not isinstance(revision, str) or not SHA.fullmatch(revision) or config.get("source_revision") != revision or
            not isinstance(job, dict) or not isinstance(database, dict) or
            not isinstance(database.get("cell"), str) or not database["cell"] or
            any(not isinstance(job.get(key), str) or not job[key] for key in
                ("url", "authorization", "tenant_id", "product_id", "project_id", "job_id")) or
            not isinstance(job.get("allowed_hosts"), list) or not job["allowed_hosts"] or
            any(not isinstance(host, str) or not host for host in job["allowed_hosts"])):
        raise ValueError("selected job and release are required")
    path = f"/v1/products/{job['product_id']}/projects/{job['project_id']}/collection-jobs/{job['job_id']}"
    parsed = urlsplit(job["url"])
    if (parsed.scheme != "https" or parsed.hostname not in job["allowed_hosts"] or
            parsed.netloc not in (parsed.hostname, parsed.hostname + ":443") or
            parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path != path or
            not job["authorization"].startswith("Bearer ") or not job["authorization"][7:] or
            any("/" in job[key] for key in
                                                            ("product_id", "project_id", "job_id"))):
        raise ValueError("selected Product job URL differs")
    return job, database


def collect(config, revision, read=native_source.gateway_read, sealed=read_batch):
    job, database = selection(config, revision)
    observed, response_digest = read(job["url"], job["authorization"], job["allowed_hosts"])
    if (not isinstance(observed, dict) or any(observed.get(key) != job[key] for key in
                                              ("tenant_id", "product_id", "project_id")) or
            observed.get("job_id") != job["job_id"] or observed.get("cell_id") != database["cell"] or
            observed.get("state") != "succeeded" or
            not isinstance(response_digest, str) or not DIGEST.fullmatch(response_digest) or
            not isinstance(observed.get("attempt_id"), str) or not observed["attempt_id"] or
            type(observed.get("lease_fence")) is not int or not 1 <= observed["lease_fence"] <= 10):
        raise ValueError("observed Product job differs or is incomplete")
    try:
        created_at = datetime.fromisoformat(observed["created_at"])
        attempt_started_at = datetime.fromisoformat(observed["attempt_started_at"])
        completed_at = datetime.fromisoformat(observed["completed_at"])
        if (created_at.utcoffset() is None or attempt_started_at.utcoffset() is None or
                completed_at.utcoffset() is None or not created_at <= attempt_started_at <= completed_at or
                completed_at > datetime.now(timezone.utc)):
            raise ValueError("Product job creation or completion time or attempt start is missing or invalid")
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Product job creation or completion time or attempt start is missing or invalid") from error
    receipt = observed.get("receipt")
    if (not isinstance(receipt, dict) or not BATCH.fullmatch(str(receipt.get("batch_id"))) or
            not DIGEST.fullmatch(str(receipt.get("content_digest"))) or
            type(receipt.get("items")) is not int or not 0 <= receipt["items"] <= 100000):
        raise ValueError("observed collection receipt is incomplete")
    identity = hashlib.sha256((job["job_id"] + "\x00" + observed["attempt_id"]).encode()).hexdigest()[:32]
    expected_batch = "-".join((identity[:8], identity[8:12], identity[12:16], identity[16:20], identity[20:]))
    if receipt["batch_id"] != expected_batch:
        raise ValueError("observed batch does not belong to Product attempt")
    batch = sealed(database, expected_batch)
    expected_fields = {"batch_id": expected_batch, "manifest_batch_id": expected_batch,
                       "cell_id": database["cell"], "manifest_cell_id": database["cell"],
                       "item_count": receipt["items"], "actual_items": receipt["items"],
                       "manifest_items": receipt["items"], "calculated_digest": receipt["content_digest"],
                       "stored_digest": receipt["content_digest"]}
    if (not isinstance(batch, dict) or any(batch.get(key) != value for key, value in expected_fields.items()) or
            any(type(batch.get(key)) is not int for key in ("item_count", "actual_items", "manifest_items")) or
            type(batch.get("generation")) is not int or batch["generation"] < 1 or
            type(batch.get("manifest_generation")) is not int or batch["manifest_generation"] != batch["generation"] or
            type(batch.get("manifest_bytes")) is not int or batch["manifest_bytes"] <= 0 or
            type(batch.get("sealed_batch_count")) is not int or batch["sealed_batch_count"] < 1 or
            type(batch.get("sealed_payload_bytes")) is not int or
            batch["sealed_payload_bytes"] < batch["manifest_bytes"] or
            batch.get("items_intact") is not True):
        raise ValueError("independently read sealed batch differs from Product receipt")
    keys, bindings = batch.get("source_keys"), batch.get("source_bindings")
    if not isinstance(keys, list) or len(keys) != 2 or not isinstance(bindings, dict) or set(bindings) != set(keys):
        raise ValueError("sealed batch has incomplete source coverage")
    tools = set()
    sealed_sources = []
    for key in keys:
        try:
            source = json.loads(key)
        except (TypeError, ValueError) as error:
            raise ValueError("sealed batch source identity differs") from error
        binding = bindings[key]
        if (not isinstance(source, dict) or source.get("CellID") != database["cell"] or
                source.get("TenantID") != job["tenant_id"] or source.get("ProjectID") != job["project_id"] or
                source.get("Tool") not in ("github", "jira") or
                not isinstance(source.get("ConnectionID"), str) or not source["ConnectionID"] or
                not isinstance(source.get("Scope"), str) or not source["Scope"] or
                not isinstance(binding, dict) or not isinstance(binding.get("id"), str) or not binding["id"] or
                type(binding.get("generation")) is not int or binding["generation"] < 1 or
                type(binding.get("revision")) is not int or binding["revision"] < 1):
            raise ValueError("sealed batch source identity differs")
        tools.add(source["Tool"])
        sealed_sources.append((source["Tool"], source["ConnectionID"], source["Scope"],
                               binding["id"], binding["generation"], binding["revision"]))
    if tools != {"github", "jira"}:
        raise ValueError("sealed batch has incomplete source coverage")
    selected = observed.get("selected_sources")
    fields = {"tool", "connection_id", "scope", "binding_id", "generation", "revision"}
    if (not isinstance(selected, list) or len(selected) != 2 or
            any(not isinstance(source, dict) or set(source) != fields or
                any(not isinstance(source[field], str) or not source[field]
                    for field in ("tool", "connection_id", "scope", "binding_id")) or
                any(type(source[field]) is not int or source[field] < 1 for field in ("generation", "revision"))
                for source in selected)):
        raise ValueError("observed Product source selection is incomplete")
    observed_sources = [(source["tool"], source["connection_id"], source["scope"],
                         source["binding_id"], source["generation"], source["revision"]) for source in selected]
    if sorted(observed_sources) != sorted(sealed_sources):
        raise ValueError("sealed batch sources differ from Product selection")
    selection_digest = hashlib.sha256(json.dumps(sorted(selected, key=lambda source: source["tool"]),
                                                sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    confirmation, confirmation_digest = read(job["url"], job["authorization"], job["allowed_hosts"])
    if confirmation != observed or confirmation_digest != response_digest:
        raise ValueError("observed Product job changed during sealed readback")
    return {"scope": "independent-collection-measurement", "source_revision": revision,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "observations": {"broker_response_sha256": response_digest,
                             "batch_id_sha256": hashlib.sha256(expected_batch.encode()).hexdigest(),
                             "selected_sources_sha256": selection_digest,
                             "sealed_manifest_sha256": batch["calculated_digest"],
                             "sealed_generation": batch["generation"], "sealed_items": batch["actual_items"],
                             "source_count": len(keys), "job_created_at": created_at.isoformat(),
                             "attempt_started_at": attempt_started_at.isoformat(),
                             "job_completed_at": completed_at.isoformat(),
                             "sealed_payload_bytes": batch["sealed_payload_bytes"],
                             "sealed_batch_count": batch["sealed_batch_count"]}}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare independently read Product and sealed collection results")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = collect(private_json(args.config), args.revision)
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
            json.dump(result, output, sort_keys=True)
    except (ValueError, OSError) as error:
        print(f"FAIL collection result source: {error if isinstance(error, ValueError) else 'source unavailable'}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
