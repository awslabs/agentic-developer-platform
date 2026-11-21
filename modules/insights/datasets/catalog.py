"""Build a project dataset solely from committed admission manifests."""

import hashlib
import io
import json
from pathlib import Path

import pyarrow as arrow
import pyarrow.parquet as parquet
from jsonschema import Draft202012Validator


MAX_INPUT_BYTES = 64 * 1024 * 1024
RECORD_SCHEMA = Draft202012Validator(json.loads(
    (Path(__file__).resolve().parents[1] / "schemas/admission-v2.json").read_text()))


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def record_sources(value, tenant_id, project_id):
    sources = set()
    if isinstance(value, dict):
        fields = {"tenant_id", "project_id", "source_connection_id"}
        if fields & value.keys():
            if (not fields <= value.keys() or value["tenant_id"] != tenant_id
                    or value["project_id"] != project_id
                    or not isinstance(value["source_connection_id"], str)
                    or not value["source_connection_id"]):
                raise ValueError("sealed source reference scope mismatch")
            sources.add(value["source_connection_id"])
        for child in value.values():
            sources.update(record_sources(child, tenant_id, project_id))
    elif isinstance(value, list):
        for child in value:
            sources.update(record_sources(child, tenant_id, project_id))
    return sources


def build(storage, bucket, sink, *, tenant_id, project_id, product_id, admission_ids, generation):
    """Verify committed inputs and project their latest source revisions."""
    if (type(generation) is not int or generation < 1 or not admission_ids
            or len(admission_ids) > 100 or len(set(admission_ids)) != len(admission_ids)):
        raise ValueError("invalid dataset generation or admissions")
    selected = {}
    inputs = []
    total_bytes = 0
    for admission_id in admission_ids:
        session_result = sink.upload_session(tenant_id, project_id, admission_id)
        admitted = sink.upload_manifest(tenant_id, project_id, admission_id)
        if not session_result or not admitted:
            raise ValueError("committed admission required")
        session, manifest = session_result[0], admitted[0]
        if (session.get("product_id") != product_id or session.get("tenant_id") != tenant_id
                or session.get("project_id") != project_id
                or manifest.get("tenant_id") != tenant_id or manifest.get("project_id") != project_id
                or manifest.get("receipt", {}).get("admission_id") != admission_id
                or manifest["receipt"].get("state") != "admitted"
                or not manifest.get("source_revision") or not manifest.get("policy_revision")
                or not manifest.get("objects") or len(manifest["objects"]) > 100
                or not manifest.get("sources")):
            raise ValueError("admission scope or receipt mismatch")
        if manifest["receipt"].get("digest") != digest(json.dumps(
                [item["sha256"] for item in manifest["objects"]], separators=(",", ":")).encode()):
            raise ValueError("admission receipt digest mismatch")
        source_set = set(manifest["sources"])
        objects = []
        batch_count = 0
        mapping_versions = set()
        unmapped_rows = 0
        seen_sources = set(session.get("sources", []))
        for index, item in enumerate(manifest["objects"]):
            expected_key = sink._upload_prefix(tenant_id, project_id) + f"objects/{admission_id}/{index}"
            if (item.get("key") != expected_key or item.get("media_type") != "application/x-ndjson"
                    or item.get("schema_version") != "admission-v2" or type(item.get("size")) is not int
                    or not 0 < item["size"] <= MAX_INPUT_BYTES or type(item.get("record_count")) is not int
                    or not 0 < item["record_count"] <= 10_000):
                raise ValueError("invalid sealed input declaration")
            total_bytes += item["size"]
            if total_bytes > MAX_INPUT_BYTES:
                raise ValueError("dataset input exceeds limit")
            body = storage.get_object(Bucket=bucket, Key=expected_key)["Body"].read(item["size"] + 1)
            if len(body) != item["size"] or digest(body) != item["sha256"]:
                raise ValueError("sealed input digest mismatch")
            lines = body.splitlines()
            if len(lines) != item["record_count"]:
                raise ValueError("sealed input row count mismatch")
            for line in lines:
                record = json.loads(line)
                if (not RECORD_SCHEMA.is_valid(record) or record["tenant_id"] != tenant_id
                        or record["project_id"] != project_id
                        or record["source_connection_id"] not in source_set):
                    raise ValueError("sealed record scope or schema mismatch")
                seen_sources.update(record_sources(record, tenant_id, project_id))
                mapping = record.get("mapping_version")
                if isinstance(mapping, str) and mapping:
                    mapping_versions.add(mapping)
                else:
                    unmapped_rows += 1
                record_type = record.get("record_type")
                if not isinstance(record_type, str):
                    record_type = ""
                identity = (record["source_connection_id"], record_type, record["record_id"])
                if identity in selected and selected[identity]["admission_id"] == admission_id:
                    raise ValueError("duplicate identity in admission")
                selected[identity] = {"source_connection_id": identity[0], "record_type": identity[1],
                                      "record_id": identity[2],
                                      "source_revision": manifest["source_revision"],
                                      "admission_id": admission_id, "record_json": encoded(record).decode()}
            batch_count += len(lines)
            objects.append({"key": expected_key, "sha256": item["sha256"], "size": item["size"],
                            "row_count": len(lines), "schema_version": item["schema_version"]})
        if batch_count != manifest.get("record_count") or seen_sources != source_set:
            raise ValueError("admission record count mismatch")
        inputs.append({"admission_id": admission_id, "receipt_digest": manifest["receipt"]["digest"],
                       "source_revision": manifest["source_revision"], "policy_revision": manifest["policy_revision"],
                       "mapping_status": ("not_recorded" if not mapping_versions else
                                          "partial" if unmapped_rows else "recorded"),
                       "mapping_versions": sorted(mapping_versions), "objects": objects, "row_count": batch_count})
    rows = [selected[key] for key in sorted(selected)]
    table = arrow.Table.from_pylist(rows, schema=arrow.schema([
        ("source_connection_id", arrow.string()), ("record_type", arrow.string()), ("record_id", arrow.string()),
        ("source_revision", arrow.string()), ("admission_id", arrow.string()),
        ("record_json", arrow.string()),
    ]))
    output = io.BytesIO()
    parquet.write_table(table, output)
    content = output.getvalue()
    manifest = {"schema_version": "dataset-manifest/2.0", "tenant_id": tenant_id,
                "project_id": project_id, "product_id": product_id, "generation": generation,
                "inputs": inputs, "row_count": len(rows),
                "objects": [{"name": "evidence.parquet", "sha256": digest(content),
                             "size": len(content), "row_count": len(rows)}]}
    return content, manifest
