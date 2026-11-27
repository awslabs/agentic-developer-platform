"""Retain admitted source revisions in addition to the general latest-only view."""

import io
import json

import pyarrow as arrow
import pyarrow.parquet as parquet

from . import catalog


def metadata_text(value):
    return value if value is None or isinstance(value, str) else catalog.encoded(value).decode()


def build(storage, bucket, sink, *, tenant_id, project_id, product_id, admission_ids, generation):
    current, manifest = catalog.build(
        storage, bucket, sink, tenant_id=tenant_id, project_id=project_id,
        product_id=product_id, admission_ids=admission_ids, generation=generation)
    revisions = []
    for admission_order, admission in enumerate(manifest["inputs"]):
        admission_id = admission["admission_id"]
        source_order = 0
        sources = []
        provenance = {name: set() for name in ("profile_revision", "binding", "source_schema_version",
                                               "mapping_version", "source_policy_version", "attempt_id",
                                               "source_snapshot")}
        for source in admission["objects"]:
            if source["schema_version"] == "report-evidence-v1":
                continue
            body = storage.get_object(Bucket=bucket, Key=source["key"])["Body"].read(source["size"] + 1)
            if len(body) != source["size"] or catalog.digest(body) != source["sha256"]:
                raise ValueError("sealed history input digest mismatch")
            for line in body.splitlines():
                record = json.loads(line)
                if record["source_connection_id"] not in sources:
                    sources.append(record["source_connection_id"])
                for name in provenance:
                    if name in record:
                        value = record[name]
                        provenance[name].add(value if isinstance(value, str) else catalog.encoded(value).decode())
                revisions.append({
                    "admission_order": admission_order, "source_order": source_order,
                    "source_connection_id": record["source_connection_id"],
                    "record_type": record["record_type"] if isinstance(record.get("record_type"), str) else "",
                    "record_id": record["record_id"],
                    "record_revision": metadata_text(record.get("record_revision", admission["source_revision"])),
                    "admission_id": admission_id, "source_revision": admission["source_revision"],
                    "event_time": metadata_text(record.get("event_time")),
                    "ingested_at": metadata_text(record.get("ingested_at")),
                    "aggregation_time": metadata_text(record.get("aggregated_at")),
                    "historical_membership": metadata_text(record.get("historical_membership")),
                    "record_json": catalog.encoded(record).decode(),
                })
                source_order += 1
        if source_order != admission["row_count"]:
            raise ValueError("sealed history row count mismatch")
        admission["source_order"] = sources
        admission["provenance"] = {name: sorted(values) for name, values in provenance.items() if values}
    table = arrow.Table.from_pylist(revisions, schema=arrow.schema([
        ("admission_order", arrow.int32()), ("source_order", arrow.int32()),
        ("source_connection_id", arrow.string()), ("record_type", arrow.string()),
        ("record_id", arrow.string()), ("record_revision", arrow.string()),
        ("admission_id", arrow.string()), ("source_revision", arrow.string()),
        ("event_time", arrow.string()), ("ingested_at", arrow.string()),
        ("aggregation_time", arrow.string()),
        ("historical_membership", arrow.string()), ("record_json", arrow.string()),
    ]))
    output = io.BytesIO()
    parquet.write_table(table, output)
    history = output.getvalue()
    manifest["history"] = {"row_count": len(revisions), "order": "admission_then_source"}
    manifest["objects"].append({"name": "history.parquet", "sha256": catalog.digest(history),
                                "size": len(history), "row_count": len(revisions)})
    return {"evidence.parquet": current, "history.parquet": history}, manifest
