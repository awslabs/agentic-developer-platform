"""Shared validation and lineage identity for source-owned evidence."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "schemas/source-evidence-v1.json").read_text()),
    format_checker=FormatChecker(),
)
DEPLOYMENT_VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "schemas/deployment-evidence-v1.json").read_text()),
    format_checker=FormatChecker(),
)


def check(document, kind, *, tenant_id, project_id, source_connection_id):
    validator = DEPLOYMENT_VALIDATOR if kind == "deployment" else VALIDATOR
    if kind != "deployment" and "report_details" in document:
        registry = Registry().with_resources((name, Resource.from_contents(
            json.loads((ROOT / "schemas" / name).read_text()))) for name in (
                "report-evidence-v1.json", "incident-report-v1.json"))
        validator = Draft202012Validator(VALIDATOR.schema, format_checker=FormatChecker(), registry=registry)
    errors = list(validator.iter_errors(document))
    if errors:
        raise ValueError(f"invalid source evidence: {errors[0].message}")
    if document["kind"] != kind or any(document[field] != value for field, value in (
        ("tenant_id", tenant_id), ("project_id", project_id),
        ("source_connection_id", source_connection_id),
    )):
        raise ValueError("source identity or kind mismatch")


def envelope(document, record_type, record_id, revision):
    return {"tenant_id": document["tenant_id"], "project_id": document["project_id"],
            "source_connection_id": document["source_connection_id"],
            "source_system": document.get("source_contract", document["kind"]),
            "source_event_id": f"{record_id}:{revision}",
            "event_time": document["produced_at"], "ingested_at": document["produced_at"],
            "schema_version": "2.0", "record_type": record_type,
            "record_id": record_id, "record_revision": revision}


def reference(record):
    return {field: record[field] for field in (
        "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision"
    )}
