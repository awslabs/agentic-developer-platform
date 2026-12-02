"""Project an authorized, complete sealed export into an immutable pipeline dataset."""

import base64
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re

import pyarrow as arrow
import pyarrow.parquet as parquet
from jsonschema import Draft202012Validator


MAX_BATCH_ROWS = 100_000
MAX_BATCH_BYTES = 100 * 1024 * 1024
MAX_PAGE_ROWS = 100
MAX_PAGE_BYTES = 1 << 20
MAX_MANIFEST_BYTES = MAX_BATCH_ROWS * 80 + 65536
SCHEMA_VERSION = "pipeline-history/1.0"
POLICY_SCHEMA = Draft202012Validator(json.loads((Path(__file__).resolve().parents[1] /
    "schemas/evidence-policy/v1/descriptor.schema.json").read_text()))
SOURCE_FIELDS = ("CellID", "TenantID", "ProjectID", "Tool", "ConnectionID", "Scope")

ROW_SCHEMA = arrow.schema([
    ("cell_id", arrow.string()), ("tenant_id", arrow.string()), ("project_id", arrow.string()),
    ("provider", arrow.string()), ("connection_id", arrow.string()), ("scope", arrow.string()),
    ("native_id", arrow.string()), ("source_revision", arrow.string()),
    ("source_generation", arrow.int64()), ("batch_id", arrow.string()),
    ("item_sha256", arrow.string()), ("native_sha256", arrow.string()),
    ("normalized_sha256", arrow.string()), ("raw_data_table", arrow.string()),
    ("raw_data_params", arrow.string()), ("raw_data_id", arrow.int64()),
    ("normalized_id", arrow.string()), ("status", arrow.string()), ("result", arrow.string()),
    ("original_status", arrow.string()), ("original_result", arrow.string()),
    ("normalized_json", arrow.string()), ("commit_sha", arrow.string()),
])


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(body):
    return hashlib.sha256(body).hexdigest()


def _go_json(value):
    return (json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            .replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").encode())


def _source_key(key):
    names = SOURCE_FIELDS + (("FeedMode", "BindingGeneration") if "FeedMode" in key else ())
    return _go_json({name: key[name] for name in names}).decode()


def _valid_source_key(encoded, cell_id, tenant_id, project_id):
    try:
        source = json.loads(encoded)
        mode = source.get("FeedMode") if isinstance(source, dict) else None
        expected = set(SOURCE_FIELDS) | ({"FeedMode", "BindingGeneration"} if mode is not None else set())
        return (isinstance(source, dict) and set(source) == expected
                and all(isinstance(source[name], str) and source[name] for name in SOURCE_FIELDS)
                and (mode is None or mode == "pipeline.runs.v1" and source["Tool"] in ("github", "gitlab")
                     and type(source["BindingGeneration"]) is int and source["BindingGeneration"] > 0)
                and source["CellID"] == cell_id and source["TenantID"] == tenant_id
                and source["ProjectID"] == project_id and source["Tool"] in ("gitlab", "jenkins", "github")
                and (source["Tool"] != "github" or re.fullmatch(r"[1-9][0-9]*", source["Scope"]))
                and _source_key(source) == encoded)
    except (ValueError, KeyError, TypeError):
        return False


def _check_policy(descriptor, observation, item_digest):
    if not POLICY_SCHEMA.is_valid(descriptor):
        raise ValueError("invalid sealed export policy descriptor")
    envelope = descriptor["envelope"]
    identity = observation["subject_ref"]
    dependencies = envelope["dependency_identities"]
    if (descriptor["item_sha256"] != item_digest or envelope["identity"] != identity
            or identity not in dependencies or len(dependencies) != len(envelope["dependency_versions"])
            or any(dependency != version["identity"] or
                   dependency["tenant_id"] != identity["tenant_id"] or
                   dependency["project_id"] != identity["project_id"]
                   for dependency, version in zip(dependencies, envelope["dependency_versions"]))):
        raise ValueError("pipeline policy does not bind the sealed source")
    policies = envelope["required_policies"]
    if (envelope["audience"] == "shared" and
            any(policy["visibility"] != "shared" or
                policy["audience_expression"] != policies[0]["audience_expression"]
                for policy in policies)):
        raise ValueError("pipeline policy does not allow shared publication")
    if descriptor["observation_sha256"] != _digest(_go_json(observation)):
        raise ValueError("pipeline policy observation digest differs from export")
    unsigned = {name: descriptor[name] for name in
                ("schema_version", "observation_sha256", "item_sha256", "envelope")}
    unsigned["descriptor_sha256"] = ""
    if descriptor["descriptor_sha256"] != _digest(_go_json(unsigned)):
        raise ValueError("pipeline policy descriptor digest differs from export")


def _document(storage, bucket, key, limit=4096):
    try:
        response = storage.get_object(Bucket=bucket, Key=key)
    except Exception as error:
        if getattr(error, "response", {}).get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None, None
        raise
    body = response["Body"].read(limit + 1)
    if len(body) > limit:
        raise ValueError("pipeline publication document exceeds limit")
    return json.loads(body), response["ETag"]


def _complete_journal(storage, bucket, key, expected):
    current, etag = _document(storage, bucket, key)
    completed = {**expected, "state": "completed"}
    if current == completed:
        return
    if current != expected:
        raise ValueError("pending publication changed during readback")
    storage.put_object(Bucket=bucket, Key=key, Body=_encoded(completed),
                       ContentType="application/json", IfMatch=etag)


def _checked_bytes(observation, name):
    raw = base64.b64decode(observation[name], validate=True)
    if _digest(raw) != observation[name.replace("bytes", "sha256")]:
        raise ValueError("source payload digest differs from sealed export")
    return raw


def _pipeline_row(observation, *, tenant_id, project_id, cell_id, batch_id, generation, item_digest):
    key = observation["source_native_key"]
    reference = observation["source_ref"]
    snapshot = observation["source_snapshot"]
    if (key["TenantID"] != tenant_id or key["ProjectID"] != project_id or key["CellID"] != cell_id
            or key["Tool"] not in ("gitlab", "jenkins", "github") or key["Kind"] != "cicd_pipelines"
            or snapshot["batch_id"] != batch_id or snapshot["generation"] != generation
            or snapshot["item_sha256"] != item_digest
            or reference != observation["subject_ref"]
            or (reference["tenant_id"], reference["project_id"],
                reference["source_connection_id"], reference["record_id"],
                reference["record_revision"]) != (
                tenant_id, project_id, key["ConnectionID"], key["NativeID"], observation["source_revision"])):
        raise ValueError("pipeline source identity or snapshot differs from sealed export")
    native_bytes = _checked_bytes(observation, "native_bytes")
    normalized = json.loads(_checked_bytes(observation, "normalized_bytes"))
    if not isinstance(normalized, dict) or not isinstance(normalized.get("id"), str) or not normalized["id"]:
        raise ValueError("missing native normalized pipeline identity")
    origin = observation["raw_data_origin"]
    if (not isinstance(origin.get("_raw_data_table"), str) or not origin["_raw_data_table"]
            or not isinstance(origin.get("_raw_data_id"), int) or origin["_raw_data_id"] < 1):
        raise ValueError("missing native pipeline provenance")
    if key["Tool"] == "github":
        raw = json.loads(native_bytes)
        if not isinstance(raw, dict) or not isinstance(raw.get("repository"), dict):
            raise ValueError("GitHub run lacks repository provenance")
        expected = f'github:GithubRun:{key["ConnectionID"]}:{key["Scope"]}:{raw.get("id")}:{raw.get("run_attempt")}'
        if (key["NativeID"] != expected or origin["_raw_data_table"] != "_raw_github_api_runs"
                or str(raw.get("repository", {}).get("id")) != key["Scope"]
                or observation["field_map_version"] != "github-actions-v1"):
            raise ValueError("GitHub run provenance does not match sealed source")
    raw = json.loads(native_bytes)
    commit_sha = raw.get("sha") if key["Tool"] == "gitlab" else raw.get("head_sha")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit_sha):
        commit_sha = None
    fields = {name: normalized.get(name) for name in ("Status", "Result", "OriginalStatus", "OriginalResult")}
    if any(value is not None and not isinstance(value, str) for value in fields.values()):
        raise ValueError("invalid normalized pipeline field")
    if key["Tool"] == "github":
        if (not isinstance(raw.get("status"), str) or not raw["status"]
                or raw.get("conclusion") is not None and not isinstance(raw["conclusion"], str)):
            raise ValueError("invalid original GitHub run state")
        fields["OriginalStatus"], fields["OriginalResult"] = raw["status"], raw.get("conclusion")
    return {
        "cell_id": cell_id, "tenant_id": tenant_id, "project_id": project_id,
        "provider": key["Tool"], "connection_id": key["ConnectionID"], "scope": key["Scope"],
        "native_id": key["NativeID"], "source_revision": observation["source_revision"],
        "source_generation": generation, "batch_id": batch_id, "item_sha256": item_digest,
        "native_sha256": observation["native_sha256"],
        "normalized_sha256": observation["normalized_sha256"],
        "raw_data_table": origin["_raw_data_table"], "raw_data_params": origin["_raw_data_params"],
        "raw_data_id": origin["_raw_data_id"], "normalized_id": normalized["id"],
        "status": fields["Status"], "result": fields["Result"],
        "original_status": fields["OriginalStatus"], "original_result": fields["OriginalResult"],
        "normalized_json": _encoded(normalized).decode(), "commit_sha": commit_sha,
    }


def utc_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("pipeline coverage requires an aware timestamp")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("pipeline coverage requires an aware timestamp")
    return instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def project_batch(pages, *, tenant_id, project_id, cell_id, generation, window, observed_at,
                  source_keys, source_bindings=None):
    """Return Parquet bytes and a content-addressed manifest; never publish a partial export."""
    if (not pages or not tenant_id or not project_id or not cell_id or generation < 1
            or not source_keys or not window or not observed_at):
        raise ValueError("complete source selection and window required")
    if (not 1 <= len(source_keys) <= 20
            or any(not isinstance(source, str) for source in source_keys)
            or len(source_keys) != len(set(source_keys))
            or any(not _valid_source_key(source, cell_id, tenant_id, project_id)
                   for source in source_keys)):
        raise ValueError("invalid owned source selection")
    if source_bindings is not None:
        validate_source_bindings(source_bindings, source_keys)
    selected_keys = {_source_key({name: json.loads(key)[name] for name in SOURCE_FIELDS}): key for key in source_keys}
    if len(selected_keys) != len(source_keys) or any(
        "FeedMode" in json.loads(key) and
        (source_bindings is None or json.loads(key)["BindingGeneration"] != source_bindings[key]["generation"])
        for key in source_keys
    ):
        raise ValueError("ambiguous source selection")
    rows = []
    digests = []
    cursor = ""
    manifest_digest = None
    batch_id = None
    mapping_version = None
    schema_version = None
    total_bytes = 0
    for index, exported in enumerate(pages):
        page = exported["page"]
        encoded = _encoded(exported)
        total_bytes += len(encoded)
        if (len(encoded) > MAX_PAGE_BYTES or len(page["items"]) > MAX_PAGE_ROWS
                or total_bytes > MAX_BATCH_BYTES or page.get("complete") != (index == len(pages) - 1)
                or index and cursor != digests[-1]):
            raise ValueError("incomplete or oversized sealed export")
        if index == 0:
            batch_id = page["batch_id"]
            manifest_digest = page["manifest_sha256"]
            mapping_version = page["mapping_version"]
            schema_version = page["schema_version"]
        if (page["batch_id"] != batch_id or page["manifest_sha256"] != manifest_digest
                or page["mapping_version"] != mapping_version or page["schema_version"] != schema_version
                or len(exported["policies"]) != sum("observation" in item for item in page["items"])):
            raise ValueError("sealed export changed during traversal")
        policies = iter(exported["policies"])
        for item in page["items"]:
            item_digest = item["item_sha256"]
            if item_digest in digests or not re.fullmatch(r"[0-9a-f]{64}", item_digest):
                raise ValueError("replayed or invalid sealed item")
            digests.append(item_digest)
            if "observation" in item:
                observation = item["observation"]
                if observation["source_snapshot"]["manifest_sha256"] != manifest_digest:
                    raise ValueError("source manifest differs from sealed export")
                selected = selected_keys.get(_source_key(observation["source_native_key"]))
                if selected is None:
                    raise ValueError("foreign pipeline source in sealed export")
                if source_bindings is not None and observation["binding"] != source_bindings[selected]:
                    raise ValueError("sealed observation differs from admitted binding")
                _check_policy(next(policies), observation, item_digest)
                key = observation["source_native_key"]
                if key["Tool"] == "github" and key["Kind"] != "cicd_pipelines":
                    if key["Kind"] not in ("cicd_tasks", "repository", "issue", "pull_request"):
                        raise ValueError("unsupported GitHub pipeline source kind")
                    native = json.loads(_checked_bytes(observation, "native_bytes"))
                    _checked_bytes(observation, "normalized_bytes")
                    if key["Kind"] == "cicd_tasks":
                        if not isinstance(native, dict):
                            raise ValueError("GitHub job lacks native provenance")
                        expected = (f'github:GithubJob:{key["ConnectionID"]}:{key["Scope"]}:'
                                    f'{native.get("run_id")}:{native.get("run_attempt")}:{native.get("id")}')
                        if (key["NativeID"] != expected
                                or observation["raw_data_origin"]["_raw_data_table"] != "_raw_github_api_jobs"
                                or observation["field_map_version"] != "github-actions-v1"):
                            raise ValueError("GitHub job provenance does not match sealed source")
                else:
                    rows.append(_pipeline_row(observation, tenant_id=tenant_id, project_id=project_id,
                                              cell_id=cell_id, batch_id=batch_id, generation=generation,
                                              item_digest=item_digest))
            elif not item.get("removal_reason"):
                raise ValueError("sealed item has no observation or removal")
        cursor = page.get("next_cursor", "")
        if page["complete"] != (cursor == "") or not page["complete"] and cursor != digests[-1]:
            raise ValueError("invalid sealed export cursor")
    if len(digests) > MAX_BATCH_ROWS:
        raise ValueError("sealed batch row limit exceeded")
    table = arrow.Table.from_pylist(rows, schema=ROW_SCHEMA)
    output = io.BytesIO()
    parquet.write_table(table, output, compression="zstd", version="2.6")
    body = output.getvalue()
    manifest = {
        "schema_version": SCHEMA_VERSION, "source_schema_version": schema_version,
        "mapping_version": mapping_version, "tenant_id": tenant_id, "project_id": project_id,
        "cell_id": cell_id, "window": window, "observed_at": observed_at,
        "sources": sorted(source_keys), "generation": generation,
        "batches": [{"batch_id": batch_id, "manifest_sha256": manifest_digest,
                     "item_sha256": digests}],
        "row_count": len(rows), "objects": [{"name": "pipelines.parquet", "sha256": _digest(body),
                                                "size": len(body), "row_count": len(rows)}],
    }
    if source_bindings is not None:
        manifest["source_bindings"] = source_bindings
    return body, manifest


def validate_source_bindings(bindings, sources):
    if (not isinstance(bindings, dict) or set(bindings) != set(sources)
            or any(not isinstance(binding, dict) or set(binding) != {"id", "generation", "revision"}
                   or not isinstance(binding["id"], str) or not binding["id"]
                   or any(type(binding[field]) is not int or binding[field] < 1 for field in ("generation", "revision"))
                   for binding in bindings.values())
            or len({binding["id"] for binding in bindings.values()}) != len(sources)):
        raise ValueError("complete immutable source bindings required")


def store_projected_batch(storage, bucket, *, parquet_bytes, manifest):
    """Read back both pinned objects; pointer advancement is a separate transaction."""
    tenant_id = manifest["tenant_id"]
    project_id = manifest["project_id"]
    for identifier in (tenant_id, project_id):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identifier) or ".." in identifier:
            raise ValueError("invalid registered dataset scope")
    if (not bucket or manifest["objects"] != [{"name": "pipelines.parquet",
            "sha256": _digest(parquet_bytes), "size": len(parquet_bytes),
            "row_count": manifest["row_count"]}]):
        raise ValueError("Parquet does not match dataset manifest")
    manifest_bytes = _encoded(manifest)
    version = _digest(manifest_bytes)
    prefix = f"pipelines/v1/{tenant_id}/{project_id}/datasets/{version}/"
    for key, body, media_type in (
            (prefix + "pipelines.parquet", parquet_bytes, "application/vnd.apache.parquet"),
            (prefix + "manifest.json", manifest_bytes, "application/json")):
        try:
            storage.put_object(Bucket=bucket, Key=key, Body=body,
                               ContentType=media_type, IfNoneMatch="*")
        except Exception as error:
            if getattr(error, "response", {}).get("Error", {}).get("Code") not in ("PreconditionFailed", "412"):
                raise
        stored = storage.get_object(Bucket=bucket, Key=key)["Body"].read(len(body) + 1)
        if stored != body:
            raise ValueError("immutable pipeline object changed during readback")
    return version


def selection_prefix(tenant_id, project_id, sources):
    return f"pipelines/v1/{tenant_id}/{project_id}/selections/{_digest(_encoded(sorted(sources)))}/"


def publication_prefix(storage, bucket, tenant_id, project_id, sources):
    """Retain the legacy first selection; isolate other independently collected sources."""
    base = f"pipelines/v1/{tenant_id}/{project_id}/"
    current, _ = _document(storage, bucket, base + "published.json")
    if current is None or sorted(current["sources"]) == sorted(sources):
        return base
    return selection_prefix(tenant_id, project_id, sources)


def publish_version(storage, bucket, *, manifest, authorize):
    """Advance the visible pointer only for an authorized, newer complete dataset."""
    if not callable(authorize) or not authorize():
        raise PermissionError("current publication authority required")
    tenant_id = manifest["tenant_id"]
    project_id = manifest["project_id"]
    for identifier in (tenant_id, project_id):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identifier) or ".." in identifier:
            raise ValueError("invalid registered dataset scope")
    version = _digest(_encoded(manifest))
    prefix = f"pipelines/v1/{tenant_id}/{project_id}/"
    manifest_key = prefix + f"datasets/{version}/manifest.json"
    body = _encoded(manifest)
    if storage.get_object(Bucket=bucket, Key=manifest_key)["Body"].read(len(body) + 1) != body:
        raise ValueError("pinned pipeline manifest not readable")
    parquet_object = manifest["objects"][0]
    data_key = prefix + f"datasets/{version}/pipelines.parquet"
    stored_data = storage.get_object(Bucket=bucket, Key=data_key)["Body"].read(parquet_object["size"] + 1)
    if len(stored_data) != parquet_object["size"] or _digest(stored_data) != parquet_object["sha256"]:
        raise ValueError("pinned pipeline object not readable")
    pointer = {"schema_version": "pipeline-pointer/1.0", "dataset_version": version,
               "generation": manifest["generation"], "sources": manifest["sources"],
               "window": manifest["window"], "manifest_sha256": version}
    state_prefix = publication_prefix(storage, bucket, tenant_id, project_id, manifest["sources"])
    key = state_prefix + "published.json"
    current, current_etag = _document(storage, bucket, key)
    if current is not None:
        if current["sources"] != pointer["sources"]:
            raise ValueError("source selection conflicts with published dataset")
        if (current["generation"] > pointer["generation"]
                or current["generation"] == pointer["generation"]
                and current["dataset_version"] == version):
            return current
        if (current["generation"] == pointer["generation"]
                or current["sources"] != pointer["sources"]):
            raise ValueError("source selection or generation conflicts with published dataset")
    pending_key = state_prefix + "pending.json"
    pending = {"schema_version": "pipeline-pending/1.0", "state": "pending", "pointer": pointer}
    prior_pending, pending_etag = _document(storage, bucket, pending_key)
    if prior_pending not in (None, pending, {**pending, "state": "completed"}):
        if (prior_pending.get("state") != "completed"
                and (prior_pending.get("pointer", {}).get("sources") != pointer["sources"]
                     or prior_pending["pointer"]["generation"] >= pointer["generation"])):
            raise ValueError("another pending pipeline publication needs reconciliation")
    if prior_pending != pending:
        storage.put_object(Bucket=bucket, Key=pending_key, Body=_encoded(pending),
                           ContentType="application/json",
                           **({"IfMatch": pending_etag} if pending_etag else {"IfNoneMatch": "*"}))
    if not authorize():
        raise PermissionError("publication authority changed")
    storage.put_object(Bucket=bucket, Key=key, Body=_encoded(pointer), ContentType="application/json",
                       **({"IfMatch": current_etag} if current_etag else {"IfNoneMatch": "*"}))
    visible, _ = _document(storage, bucket, key)
    if visible != pointer:
        raise ValueError("pipeline pointer did not read back")
    _complete_journal(storage, bucket, pending_key, pending)
    return pointer


def reconcile_pending(storage, bucket, *, tenant_id, project_id, authorize, sources=None):
    """Resume the exact pending dataset, checking immutable objects and current authority."""
    for identifier in (tenant_id, project_id):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identifier) or ".." in identifier:
            raise ValueError("invalid registered dataset scope")
    prefix = f"pipelines/v1/{tenant_id}/{project_id}/"
    state_prefix = publication_prefix(storage, bucket, tenant_id, project_id, sources) if sources is not None else prefix
    pending_key = state_prefix + "pending.json"
    pending, _ = _document(storage, bucket, pending_key)
    if pending is None or pending.get("state") == "completed":
        return None
    if (set(pending) != {"schema_version", "state", "pointer"}
            or pending["schema_version"] != "pipeline-pending/1.0"
            or pending["state"] != "pending" or not isinstance(pending["pointer"], dict)):
        raise ValueError("invalid pending pipeline publication")
    pointer = pending["pointer"]
    version = pointer.get("dataset_version")
    if (not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version)
            or pointer.get("schema_version") != "pipeline-pointer/1.0"
            or pointer.get("manifest_sha256") != version):
        raise ValueError("invalid pending pipeline pointer")
    manifest_key = prefix + f"datasets/{version}/manifest.json"
    manifest_limit = MAX_MANIFEST_BYTES
    manifest_bytes = storage.get_object(Bucket=bucket, Key=manifest_key)["Body"].read(manifest_limit + 1)
    if len(manifest_bytes) > manifest_limit or _digest(manifest_bytes) != version:
        raise ValueError("pending pipeline manifest damaged")
    manifest = json.loads(manifest_bytes)
    if (sources is not None and manifest["sources"] != sorted(sources)
            or manifest["tenant_id"] != tenant_id or manifest["project_id"] != project_id
            or manifest["generation"] != pointer.get("generation")
            or manifest["sources"] != pointer.get("sources")
            or manifest["window"] != pointer.get("window")):
        raise ValueError("pending pipeline scope or generation changed")
    result = publish_version(storage, bucket, manifest=manifest, authorize=authorize)
    _complete_journal(storage, bucket, pending_key, pending)
    return result


def stage_completed_export(*, fetch_page, confirmed_receipt, current_authority, storage, bucket,
                           tenant_id, project_id, cell_id, generation, window, observed_at,
                           source_keys, source_bindings=None):
    """Consume the original job's authorized export, without accepting uploader storage paths.

    The collection worker supplies a fresh sealed receipt and an authorized page
    callback. Publication of the visible pointer follows separate final checks.
    """
    if not callable(fetch_page) or not callable(confirmed_receipt) or not callable(current_authority):
        raise ValueError("registered job and current authority callbacks required")
    receipt = confirmed_receipt()
    if (not isinstance(receipt, dict) or not receipt.get("batch_id")
            or not receipt.get("content_digest") or not isinstance(receipt.get("items"), int)
            or receipt["items"] < 0 or receipt["items"] > MAX_BATCH_ROWS):
        raise ValueError("successful sealed collection receipt required")
    pages = []
    cursor = ""
    item_count = 0
    while True:
        if not current_authority():
            raise PermissionError("publication authority changed")
        exported = fetch_page(cursor, MAX_PAGE_ROWS, MAX_PAGE_BYTES)
        page = exported["page"]
        if page["batch_id"] != receipt["batch_id"] or page["manifest_sha256"] != receipt["content_digest"]:
            raise ValueError("export differs from completed sealed collection")
        item_count += len(page["items"])
        if item_count > receipt["items"] or len(pages) >= (MAX_BATCH_ROWS // MAX_PAGE_ROWS + 1):
            raise ValueError("sealed export exceeded admitted batch")
        pages.append(exported)
        if page["complete"]:
            break
        next_cursor = page.get("next_cursor", "")
        if not next_cursor or next_cursor == cursor:
            raise ValueError("stalled sealed export cursor")
        cursor = next_cursor
    if item_count != receipt["items"]:
        raise ValueError("sealed export omits admitted items")
    data, manifest = project_batch(pages, tenant_id=tenant_id, project_id=project_id,
                                   cell_id=cell_id, generation=generation, window=window,
                                   observed_at=observed_at, source_keys=source_keys,
                                   source_bindings=source_bindings)
    if not current_authority():
        raise PermissionError("publication authority changed")
    if source_bindings is not None:
        legacy_manifest = {key: value for key, value in manifest.items() if key != "source_bindings"}
        legacy_version = _digest(_encoded(legacy_manifest))
        legacy, _ = _document(storage, bucket, f"pipelines/v1/{tenant_id}/{project_id}/datasets/{legacy_version}/manifest.json", MAX_MANIFEST_BYTES)
        if legacy == legacy_manifest:
            manifest = legacy_manifest
    return store_projected_batch(storage, bucket, parquet_bytes=data, manifest=manifest)
