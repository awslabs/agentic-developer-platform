"""Project source-owned usage pages without attributing tenant residuals."""

from datetime import datetime

from insights.emitter.usage_adapter import VALIDATOR


def normalize(document, *, tenant_id, project_id, source_connection_id):
    page = document.get("page")
    observed_at = document.get("observed_at")
    if (source_connection_id != "adp.usage" or not VALIDATOR.is_valid(page)
            or page["tenant_id"] != tenant_id or page["project_id"] != project_id
            or page["source_stream"] != "project" or not document.get("product_id")
            or not isinstance(observed_at, str)
            or datetime.fromisoformat(observed_at.replace("Z", "+00:00")).tzinfo is None):
        raise ValueError("unqualified source-owned usage page")
    records = []
    for line in page["items"]:
        if line["project_id"] != project_id or line["tenant_id"] != tenant_id:
            raise ValueError("usage line outside selected project")
        records.append({"tenant_id": tenant_id, "project_id": project_id,
                        "product_id": document["product_id"], "source_connection_id": source_connection_id,
                        "record_type": "usage_line", "record_id": line["line_id"],
                        "record_revision": line["source_event_id"], "source_revision": page["source_revision"],
                        "event_time": observed_at, "ingested_at": observed_at,
                        "run_id": line["run_id"], "attempt_id": line["attempt_id"],
                        "adjustment_of": line["adjustment_of"], "source_sequence": line["source_sequence"],
                        "basis": line["basis"], "currency": line["currency"],
                        "amount_state": line["amount_state"], "amount": line["amount"]})
    return records
