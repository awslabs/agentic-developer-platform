"""Read a collection receipt and its sealed batch through separate authorities."""

import argparse
import base64
import binascii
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
import provider_profile_source
import provider_evidence
import verify_campaign
from provider_profile_source import private_json


SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
BATCH = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
MAX_READBACK = 32768
MAX_ROW_READBACK = 1024 * 1024
NATIVE_TOOLS = {"github", "jira"}
EXPANDED_TOOLS = NATIVE_TOOLS | {"sonarqube", "jenkins", "argocd", "gitlab", "pagerduty", "linear", "slack"}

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

ROWS_QUERY = """
WITH sealed AS (
    SELECT batch_id, cell_id, encode(content_digest, 'hex') AS digest,
           convert_from(manifest_payload, 'UTF8')::jsonb AS manifest
    FROM devlake_meta.collection_batch_manifests
    WHERE cell_id = :'cell' AND batch_id = :'batch'::uuid
), digests AS (
    SELECT entry.value FROM sealed, jsonb_array_elements(sealed.manifest->'ItemDigests') AS entry(value)
    LIMIT 101
), items AS (
    SELECT item.item_key, item.item_payload, item.native_payload, item.normalized_payload, item.payload_digest
    FROM devlake_meta.collection_batch_items AS item
    JOIN sealed ON sealed.batch_id = item.batch_id
    ORDER BY item.item_key LIMIT 101
)
SELECT json_build_object('cell_id', sealed.cell_id, 'manifest_sha256', sealed.digest,
    'manifest_item_digests', (SELECT coalesce(json_agg(value), '[]'::json) FROM digests),
    'items', (SELECT coalesce(json_agg(json_build_object(
        'key', item_key, 'payload', encode(item_payload, 'base64'),
        'native', encode(native_payload, 'base64'), 'normalized', encode(normalized_payload, 'base64'),
        'sha256', encode(payload_digest, 'hex')) ORDER BY item_key), '[]'::json) FROM items))
FROM sealed;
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


def read_rows(database, batch_id, broker=publish.broker, execute=subprocess.run):
    if not isinstance(batch_id, str) or not BATCH.fullmatch(batch_id):
        raise ValueError("selected reader, cell or batch differs")
    return _read_query(database, ROWS_QUERY, broker, execute, batch_id=batch_id, max_bytes=MAX_ROW_READBACK)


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


def _read_query(database, query, broker, execute, batch_id=None, max_bytes=MAX_READBACK):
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
    if not isinstance(raw, bytes) or len(raw) > max_bytes or len(raw.splitlines()) != 1:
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
    if (not isinstance(keys, list) or len(keys) not in (2, 9) or
            not isinstance(bindings, dict) or set(bindings) != set(keys)):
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
                source.get("Tool") not in EXPANDED_TOOLS or
                not isinstance(source.get("ConnectionID"), str) or not source["ConnectionID"] or
                not isinstance(source.get("Scope"), str) or not source["Scope"] or
                not isinstance(binding, dict) or not isinstance(binding.get("id"), str) or not binding["id"] or
                type(binding.get("generation")) is not int or binding["generation"] < 1 or
                type(binding.get("revision")) is not int or binding["revision"] < 1):
            raise ValueError("sealed batch source identity differs")
        tools.add(source["Tool"])
        sealed_sources.append((source["Tool"], source["ConnectionID"], source["Scope"],
                               binding["id"], binding["generation"], binding["revision"]))
    if tools not in (NATIVE_TOOLS, EXPANDED_TOOLS):
        raise ValueError("sealed batch has incomplete source coverage")
    selected = observed.get("selected_sources")
    fields = {"tool", "connection_id", "scope", "binding_id", "generation", "revision"}
    if (not isinstance(selected, list) or len(selected) != len(keys) or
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


def read_native_sample(sample, raw, origin, read):
    if sample["key"]["Tool"] != "linear":
        return read(sample.get("url"), sample.get("authorization"), sample.get("allowed_hosts"))
    scope = sample["key"]["Scope"]
    table = origin["_raw_data_table"]
    if table == "_raw_linear_teams":
        query = "query { team(id: " + json.dumps(scope) + ") { id name } }"
    elif table == "_raw_linear_issues" and isinstance(raw.get("id"), str) and raw["id"]:
        query = (
            "query { team(id: " + json.dumps(scope) + ") { id issues(first: 2, filter: { id: { eq: "
            + json.dumps(raw["id"]) + " } }) { nodes { id identifier number title description url priority estimate "
            "createdAt updatedAt startedAt completedAt canceledAt state { id name type } assignee { id } "
            "creator { id } cycle { id } parent { id } labels(first: 50) { nodes { id name } } } "
            "pageInfo { hasNextPage endCursor } } } }"
        )
    else:
        raise ValueError("native Linear record identity is unavailable")
    document, digest = read(sample.get("url"), sample.get("authorization"), sample.get("allowed_hosts"),
                            body={"query": query})
    try:
        team = document["data"]["team"]
        if document.get("errors") or team["id"] != scope:
            raise ValueError()
        if table == "_raw_linear_teams":
            return team, digest
        issues = team["issues"]
        nodes = issues["nodes"]
        if (not isinstance(nodes, list) or len(nodes) != 1 or not isinstance(nodes[0], dict) or
                nodes[0].get("id") != raw["id"] or issues["pageInfo"]["hasNextPage"] is not False):
            raise ValueError()
        return nodes[0], digest
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("independently read native Linear event differs from selected scope") from error


def collect_normalized(config, revision, read=native_source.gateway_read, sealed=read_batch,
                       rows=read_rows, native=provider_profile_source.read_json, provider_selection=None):
    measured = collect(config, revision, read, sealed)
    job, database = selection(config, revision)
    samples = config.get("native_samples")
    if (not isinstance(samples, list) or len(samples) != measured["observations"]["sealed_items"] or
            not 2 <= len(samples) <= 100):
        raise ValueError("independent native sample inventory differs from sealed batch")
    batch_id = source_batch_id(job, proof=measured["observations"], read=read)
    batch = sealed(database, batch_id)
    observed = rows(database, batch_id)
    proof = measured["observations"]
    if (not isinstance(batch, dict) or batch.get("calculated_digest") != proof["sealed_manifest_sha256"] or
            batch.get("generation") != proof["sealed_generation"] or
            batch.get("actual_items") != proof["sealed_items"] or
            not isinstance(observed, dict) or observed.get("cell_id") != database["cell"] or
            observed.get("manifest_sha256") != proof["sealed_manifest_sha256"] or
            not isinstance(observed.get("items"), list) or len(observed["items"]) != len(samples) or
            not isinstance(observed.get("manifest_item_digests"), list) or
            len(observed["manifest_item_digests"]) != len(samples)):
        raise ValueError("independent normalized batch differs from sealed manifest")
    expected = {}
    for entry in observed["manifest_item_digests"]:
        if (not isinstance(entry, dict) or not isinstance(entry.get("Key"), dict) or
                not isinstance(entry.get("SHA256"), str)):
            raise ValueError("normalized manifest item differs")
        key = json.dumps(entry["Key"], sort_keys=True, separators=(",", ":"))
        if key in expected or not DIGEST.fullmatch(entry["SHA256"]):
            raise ValueError("normalized manifest item is duplicated or invalid")
        expected[key] = entry["SHA256"]
    indexed = {}
    for sample in samples:
        if not isinstance(sample, dict) or not isinstance(sample.get("key"), dict):
            raise ValueError("independent native sample inventory differs")
        key_text = json.dumps(sample["key"], sort_keys=True, separators=(",", ":"))
        if key_text in indexed:
            raise ValueError("independent native samples are duplicated")
        indexed[key_text] = sample
    if provider_selection is not None:
        provider_evidence.selection_digest(provider_selection, revision)
    bindings = {json.dumps(json.loads(key), sort_keys=True, separators=(",", ":")): binding
                for key, binding in batch["source_bindings"].items()}
    source_fields = ("CellID", "TenantID", "ProjectID", "Tool", "ConnectionID", "Scope")
    for sample in indexed.values():
        source_key = sample["key"]
        binding_key = json.dumps({name: source_key.get(name) for name in source_fields},
                                 sort_keys=True, separators=(",", ":"))
        binding = bindings.get(binding_key)
        if (not isinstance(binding, dict) or source_key.get("CellID") != database["cell"] or
                source_key.get("TenantID") != job["tenant_id"] or
                source_key.get("ProjectID") != job["project_id"]):
            raise ValueError("normalized row source scope differs from sealed batch")
        tool = source_key.get("Tool")
        if provider_selection is not None and tool in provider_evidence.PROVIDERS:
            selected = provider_selection["providers"][tool]
            if (source_key.get("TenantID") != selected["tenant_id"] or
                    source_key.get("ProjectID") != selected["project_id"] or
                    source_key.get("ConnectionID") != selected["connection_id"] or
                    binding.get("id") != selected["binding_id"] or
                    binding.get("generation") != selected["source_generation"] or
                    binding.get("revision") != selected["binding_revision"]):
                raise ValueError("selected provider source binding differs from sealed batch")
    matched = set()
    normalized = {}
    provider_rows = {}
    for record in observed["items"]:
        if not isinstance(record, dict) or not isinstance(record.get("key"), str):
            raise ValueError("normalized sample or row differs")
        try:
            key = json.loads(record["key"])
            key_text = json.dumps(key, sort_keys=True, separators=(",", ":"))
            sample = indexed.get(key_text)
            if (not isinstance(key, dict) or sample is None or key_text not in expected or key_text in matched or
                    record.get("sha256") != expected[key_text]):
                raise ValueError("normalized sample or row differs")
            if any(not isinstance(record.get(field), str) for field in ("payload", "native", "normalized")):
                raise ValueError("normalized payload encoding differs")
            payload, original, mapped = (base64.b64decode(record[field].replace("\n", ""), validate=True)
                                         for field in ("payload", "native", "normalized"))
            item = json.loads(payload)
            raw = json.loads(original)
            mapped_fields = json.loads(mapped)
            if (not isinstance(item, dict) or item.get("Key") != key or
                    item.get("NativeBytes") != base64.b64encode(original).decode() or
                    item.get("NormalizedBytes") != base64.b64encode(mapped).decode() or
                    hashlib.sha256(payload).hexdigest() != record["sha256"] or
                    not isinstance(raw, dict) or not isinstance(mapped_fields, dict)):
                raise ValueError("normalized payload or original bytes differ")
        except (KeyError, TypeError, UnicodeError, ValueError, binascii.Error) as error:
            raise ValueError("normalized payload or original bytes differ") from error
        origin = item.get("RawDataOrigin")
        try:
            origin_params = json.loads(origin.get("_raw_data_params", "{}")) if isinstance(origin, dict) else None
        except (TypeError, ValueError):
            origin_params = None
        if (not isinstance(origin, dict) or
                not str(origin.get("_raw_data_table", "")).startswith("_raw_" + key["Tool"] + "_") or
                type(origin.get("_raw_data_id")) is not int or origin["_raw_data_id"] < 1 or
                not isinstance(origin_params, dict) or
                item.get("NativeConnectionID") != origin_params.get("connectionId") or
                not isinstance(item.get("Revision"), str) or not item["Revision"] or
                not isinstance(item.get("FieldMapVersion"), str) or not item["FieldMapVersion"] or
                not isinstance(item.get("SchemaVersion"), str) or not item["SchemaVersion"] or
                not isinstance(item.get("PolicyVersion"), str) or not item["PolicyVersion"] or
                item.get("Links") not in (None, [])):
            raise ValueError("normalized raw lineage or version differs")
        fields = sample.get("fields")
        if (not isinstance(fields, list) or not fields or
                any(not isinstance(field, dict) or set(field) != {"native", "normalized"} or
                    not isinstance(field["native"], str) or not isinstance(field["normalized"], str) or
                    field["native"] not in raw or field["normalized"] not in mapped_fields or
                    str(raw[field["native"]]).lower() != str(mapped_fields[field["normalized"]]).lower()
                    for field in fields)):
            raise ValueError("native field differs from normalized result")
        native_record, native_digest = read_native_sample(sample, raw, origin, native)
        if native_record != raw or not isinstance(native_digest, str) or not DIGEST.fullmatch(native_digest):
            raise ValueError("independently read native event differs from sealed row")
        matched.add(key_text)
        normalized[key_text] = hashlib.sha256(mapped).hexdigest()
        provider_rows[key["Tool"]] = provider_rows.get(key["Tool"], 0) + 1
    if matched != set(expected):
        raise ValueError("independent native samples do not cover the sealed batch")
    if provider_selection is not None and set(provider_rows) != EXPANDED_TOOLS:
        raise ValueError("selected provider coverage is incomplete")
    proof["normalized_rows"] = len(matched)
    proof["normalized_rows_by_provider"] = provider_rows
    proof["normalized_rows_sha256"] = hashlib.sha256(json.dumps(normalized, sort_keys=True).encode()).hexdigest()
    measured["scope"] = "independent-normalized-collection-measurement"
    return measured


def source_batch_id(job, proof, read):
    observed, digest = read(job["url"], job["authorization"], job["allowed_hosts"])
    attempt_id = observed.get("attempt_id") if isinstance(observed, dict) else None
    if (not isinstance(attempt_id, str) or not attempt_id or
            digest != proof["broker_response_sha256"]):
        raise ValueError("normalized collection attempt changed")
    identity = hashlib.sha256((job["job_id"] + "\x00" + attempt_id).encode()).hexdigest()[:32]
    return "-".join((identity[:8], identity[8:12], identity[12:16], identity[16:20], identity[20:]))


def validate_provider_receipt(receipt, row, manifest):
    pins = verify_campaign._pilot_pins(manifest)
    proof = receipt.get("observations", {}).get("normalized_collection") if isinstance(receipt, dict) else None
    if (row.get("criterion_id") != "S14-AC-03" or row.get("scenario_id") != "SCN-03" or
            row.get("issue") != 9449 or
            row.get("scenario_reference") != "modules/insights/tests/devlake_poc/test_s14_tool_sources.py" or
            not isinstance(receipt, dict) or set(receipt) != set(pins) | {
                "criterion_id", "scenario_id", "observer", "evidence_ref", "outcome", "observations"} or
            any(receipt.get(name) != value for name, value in pins.items()) or
            receipt.get("criterion_id") != row["criterion_id"] or
            receipt.get("scenario_id") != row["scenario_id"] or
            receipt.get("evidence_ref") != row["scenario_reference"] or
            receipt.get("observer") != "independent-normalized-collection-source" or
            receipt.get("outcome") != "pass" or
            not isinstance(receipt.get("observations"), dict) or
            set(receipt["observations"]) != {"normalized_collection", "provider_selection_digest"} or
            receipt["observations"]["provider_selection_digest"] != provider_evidence.selection_digest(
                manifest.get("provider_selection"), pins["source_revision"]) or
            not isinstance(proof, dict) or proof.get("scope") != "independent-normalized-collection-measurement" or
            proof.get("source_revision") != pins["source_revision"] or
            not isinstance(proof.get("observations"), dict)):
        raise ValueError("S14 normalized provider receipt differs from pinned campaign")
    observed = proof["observations"]
    if (observed.get("source_count") != 9 or type(observed.get("sealed_items")) is not int or
            not 9 <= observed["sealed_items"] <= 100 or
            observed.get("normalized_rows") != observed["sealed_items"] or
            any(not isinstance(observed.get(name), str) or not DIGEST.fullmatch(observed[name])
                for name in ("broker_response_sha256", "sealed_manifest_sha256", "normalized_rows_sha256")) or
            type(observed.get("sealed_generation")) is not int or observed["sealed_generation"] < 1):
        raise ValueError("S14 normalized provider receipt lacks sealed native rows")
    provider_rows = observed.get("normalized_rows_by_provider")
    if (not isinstance(provider_rows, dict) or set(provider_rows) != EXPANDED_TOOLS or
            any(type(count) is not int or count < 1 for count in provider_rows.values()) or
            sum(provider_rows.values()) != observed["normalized_rows"]):
        raise ValueError("S14 normalized provider coverage is incomplete")
    verify_campaign._instant(proof.get("observed_at"))


def provider_receipt(manifest, plan, config, measure=collect_normalized):
    pins = verify_campaign._pilot_pins(manifest)
    row = verify_campaign.required_pilot_criteria(plan)["S14-AC-03"]
    selection = manifest.get("provider_selection")
    digest = provider_evidence.selection_digest(selection, pins["source_revision"])
    measured = measure(config, pins["source_revision"], provider_selection=selection)
    receipt = {**pins, "criterion_id": "S14-AC-03", "scenario_id": "SCN-03",
               "observer": "independent-normalized-collection-source", "evidence_ref": row["scenario_reference"],
               "outcome": "pass", "observations": {"normalized_collection": measured,
                                                    "provider_selection_digest": digest}}
    validate_provider_receipt(receipt, row, manifest)
    return receipt


def validate_original_collection_receipt(receipt, row, manifest):
    pins = verify_campaign._pilot_pins(manifest)
    criterion_id = row.get("criterion_id")
    proof = receipt.get("observations", {}).get("normalized_collection") if isinstance(receipt, dict) else None
    if (criterion_id not in {f"{story}-AC-{number:02}" for story in ("S03", "S04")
                             for number in range(1, 4)} or
            not isinstance(receipt, dict) or set(receipt) != set(pins) | {
                "criterion_id", "scenario_id", "observer", "evidence_ref", "outcome", "observations"} or
            any(receipt.get(name) != value for name, value in pins.items()) or
            receipt.get("criterion_id") != criterion_id or receipt.get("scenario_id") != row.get("scenario_id") or
            receipt.get("evidence_ref") != row.get("scenario_reference") or
            receipt.get("observer") != "independent-normalized-collection-source" or
            receipt.get("outcome") != "not-run" or
            not isinstance(receipt.get("observations"), dict) or
            set(receipt["observations"]) != {"normalized_collection", "missing_live_proof"} or
            receipt["observations"]["missing_live_proof"] != [
                "admitted-object-readback", "scenario-and-export-qualification"] or
            not isinstance(proof, dict) or proof.get("scope") != "independent-normalized-collection-measurement" or
            proof.get("source_revision") != pins["source_revision"] or
            not isinstance(proof.get("observations"), dict)):
        raise ValueError("S03/S04 collection receipt differs from pinned campaign")
    observed = proof["observations"]
    if (observed.get("source_count") != 2 or type(observed.get("sealed_items")) is not int or
            not 2 <= observed["sealed_items"] <= 100 or
            observed.get("normalized_rows") != observed["sealed_items"] or
            any(not isinstance(observed.get(name), str) or not DIGEST.fullmatch(observed[name])
                for name in ("broker_response_sha256", "sealed_manifest_sha256", "normalized_rows_sha256")) or
            type(observed.get("sealed_generation")) is not int or observed["sealed_generation"] < 1):
        raise ValueError("S03/S04 receipt lacks independently read native rows")
    verify_campaign._instant(proof.get("observed_at"))


def original_collection_receipt(manifest, plan, config, criterion_id, measure=collect_normalized):
    pins = verify_campaign._pilot_pins(manifest)
    row = verify_campaign.required_pilot_criteria(plan).get(criterion_id)
    if row is None or criterion_id not in {f"{story}-AC-{number:02}" for story in ("S03", "S04")
                                         for number in range(1, 4)}:
        raise ValueError("original collection criterion is unavailable")
    measured = measure(config, pins["source_revision"])
    receipt = {**pins, "criterion_id": criterion_id, "scenario_id": row["scenario_id"],
               "observer": "independent-normalized-collection-source",
               "evidence_ref": row["scenario_reference"], "outcome": "not-run",
               "observations": {"normalized_collection": measured, "missing_live_proof": [
                   "admitted-object-readback", "scenario-and-export-qualification"]}}
    validate_original_collection_receipt(receipt, row, manifest)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare independently read Product and sealed collection results")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--criterion-id", choices=[f"{story}-AC-{number:02}"
                                                   for story in ("S03", "S04") for number in range(1, 4)] +
                                                  ["S14-AC-03"])
    args = parser.parse_args(argv)
    try:
        if args.manifest is not None:
            manifest = private_json(args.manifest)
            mapping_bytes = (Path(__file__).resolve().parents[4] /
                             "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
            mapping = json.loads(mapping_bytes)
            if (manifest.get("acceptance_mapping_sha256") != hashlib.sha256(mapping_bytes).hexdigest() or
                    manifest.get("source_revision") != args.revision):
                raise ValueError("accepted source mapping differs from pinned campaign")
            config = private_json(args.config)
            result = (provider_receipt(manifest, mapping, config) if args.criterion_id == "S14-AC-03"
                      else original_collection_receipt(manifest, mapping, config, args.criterion_id))
        else:
            if args.criterion_id is not None:
                raise ValueError("protected campaign manifest is required for a criterion")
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
