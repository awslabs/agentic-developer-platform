"""Build a project dataset solely from committed admission manifests."""

import hashlib
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pyarrow as arrow
import pyarrow.parquet as parquet
from jsonschema import Draft202012Validator


MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_ADMISSIONS = 1000
RECORD_SCHEMA = Draft202012Validator(json.loads(
    (Path(__file__).resolve().parents[1] / "schemas/admission-v2.json").read_text()))
REPORT_SCHEMA = Draft202012Validator(json.loads(
    (Path(__file__).resolve().parents[1] / "schemas/report-evidence-v1.json").read_text()))
REPORT_MEDIA_TYPES = {"junit": "application/xml", "cobertura": "application/xml",
                      "coverage.py": "application/json", "lcov": "text/plain",
                      "sarif": "application/sarif+json", "gate-decision": "application/json", "incident-report": "application/json"}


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


def build(storage, bucket, sink, *, tenant_id, project_id, product_id, admission_ids, generation, history_records=None):
    """Verify committed inputs and project their latest source revisions."""
    if (type(generation) is not int or generation < 1 or not admission_ids
            or len(admission_ids) > MAX_ADMISSIONS or len(set(admission_ids)) != len(admission_ids)):
        raise ValueError("invalid dataset generation or admissions")
    selected = {}
    inputs = []
    total_bytes = 0
    def load(admission_id):
        return (admission_id, sink.upload_session(tenant_id, project_id, admission_id),
                sink.upload_manifest(tenant_id, project_id, admission_id))
    with ThreadPoolExecutor(max_workers=8) as executor:
        loaded = list(executor.map(load, admission_ids))
    # Reserve the complete input budget before overlapping immutable S3 reads.
    # The existing scope, receipt, schema and reference checks below still run
    # in admission order, so concurrency cannot change revision precedence.
    read_plan = []
    planned_bytes = 0
    for admission_id, session_result, admitted in loaded:
        if not session_result or not admitted:
            raise ValueError("committed admission required")
        for index, item in enumerate(admitted[0].get("objects", [])):
            expected_key = sink._upload_prefix(tenant_id, project_id) + f"objects/{admission_id}/{index}"
            size = item.get("size")
            if item.get("key") != expected_key or type(size) is not int or not 0 < size <= MAX_INPUT_BYTES:
                raise ValueError("invalid sealed input declaration")
            planned_bytes += size
            if planned_bytes > MAX_INPUT_BYTES:
                raise ValueError("admitted input exceeds byte limit")
            read_plan.append((expected_key, size))
    def read_input(item):
        key, size = item
        body = storage.get_object(Bucket=bucket, Key=key)["Body"].read(size + 1)
        if len(body) != size:
            raise ValueError("sealed input size mismatch")
        return key, body
    with ThreadPoolExecutor(max_workers=8) as executor:
        sealed_bodies = dict(executor.map(read_input, read_plan))
    for admission_id, session_result, admitted in loaded:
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
        declarations = manifest["objects"]
        has_reports = any("report" in item for item in declarations)
        receipt_input = ([{"sha256": item["sha256"], "report": item.get("report")} for item in declarations]
                         if has_reports else [item["sha256"] for item in declarations])
        receipt_bytes = encoded(receipt_input) if has_reports else json.dumps(
            receipt_input, separators=(",", ":")).encode()
        if manifest["receipt"].get("digest") != digest(receipt_bytes):
            raise ValueError("admission receipt digest mismatch")
        if session.get("objects") and [{key: value for key, value in item.items() if key != "key"}
                                       for item in declarations] != session["objects"]:
            raise ValueError("sealed input differs from session declaration")
        source_set = set(manifest["sources"])
        objects = []
        batch_count = 0
        mapping_versions = set()
        unmapped_rows = 0
        seen_sources = set(session.get("sources", []))
        referenced_reports = set()
        reports = set()
        report_pairs = set()
        for item in declarations:
            if "report" in item:
                report = item["report"]
                if not REPORT_SCHEMA.is_valid(report):
                    raise ValueError("invalid report attachment")
                pair = (report["artifact_id"], report["version_id"])
                if pair in report_pairs:
                    raise ValueError("duplicate report attachment")
                report_pairs.add(pair)
                reports.add((*pair, report["sha256"]))
        for index, item in enumerate(manifest["objects"]):
            expected_key = sink._upload_prefix(tenant_id, project_id) + f"objects/{admission_id}/{index}"
            report = item.get("report")
            if (item.get("key") != expected_key or type(item.get("size")) is not int
                    or not 0 < item["size"] <= (16 * 1024 * 1024 if report else MAX_INPUT_BYTES)
                    or type(item.get("record_count")) is not int):
                raise ValueError("invalid sealed input declaration")
            if report is not None:
                if (not REPORT_SCHEMA.is_valid(report) or item.get("schema_version") != "report-evidence-v1"
                        or item["media_type"] != REPORT_MEDIA_TYPES[report["format"]]
                        or item["record_count"] != 0 or item["sha256"] != report["sha256"]):
                    raise ValueError("invalid report attachment")
                identity = (report["artifact_id"], report["version_id"], report["sha256"])
            elif (item.get("media_type") != "application/x-ndjson"
                  or item.get("schema_version") != "admission-v2"
                  or not 0 < item["record_count"] <= 10_000):
                raise ValueError("invalid sealed input declaration")
            total_bytes += item["size"]
            if total_bytes > MAX_INPUT_BYTES:
                raise ValueError("dataset input exceeds limit")
            body = sealed_bodies.pop(expected_key)
            if len(body) != item["size"] or digest(body) != item["sha256"]:
                raise ValueError("sealed input digest mismatch")
            if report is not None:
                objects.append({"key": expected_key, "sha256": item["sha256"], "size": item["size"],
                                "row_count": 0, "schema_version": item["schema_version"],
                                "media_type": item["media_type"], "report": report})
                continue
            lines = body.splitlines()
            if len(lines) != item["record_count"]:
                raise ValueError("sealed input row count mismatch")
            for line in lines:
                record = json.loads(line)
                if (not RECORD_SCHEMA.is_valid(record) or record["tenant_id"] != tenant_id
                        or record["project_id"] != project_id
                        or record["source_connection_id"] not in source_set):
                    raise ValueError("sealed record scope or schema mismatch")
                if history_records is not None:
                    history_records.setdefault(admission_id, []).append(record)
                seen_sources.update(record_sources(record, tenant_id, project_id))
                for reference in [record.get("report"), *(record.get("artifact_refs") or [])]:
                    if isinstance(reference, dict) and "artifact_id" in reference:
                        identity = (reference.get("artifact_id"), reference.get("version_id"),
                                    reference.get("sha256"))
                        if identity in reports or any(identity[:2] == attached[:2] for attached in reports):
                            referenced_reports.add(identity)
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
        if (batch_count != manifest.get("record_count") or seen_sources != source_set
                or reports != referenced_reports):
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
