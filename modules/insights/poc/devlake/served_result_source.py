"""Observe an authorized Insights result without treating supplied timestamps as read evidence."""

import math
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import native_source
from verify_campaign import _instant


REFERENCE_FIELDS = ("tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")


def selection(config, revision):
    gateway = config.get("gateway") if isinstance(config, dict) else None
    bindings = config.get("bindings") if isinstance(config, dict) else None
    if (not isinstance(config, dict) or config.get("source_revision") != revision or
            not isinstance(gateway, dict) or not isinstance(bindings, dict) or not bindings):
        raise ValueError("pinned served result source and frozen updates required")
    required = ("url", "authorization", "tenant_id", "project_id", "product_id", "dataset_version", "as_of")
    if (any(not isinstance(gateway.get(key), str) or not gateway[key] for key in required) or
            not isinstance(gateway.get("allowed_hosts"), list) or not gateway["allowed_hosts"] or
            any(not isinstance(host, str) or not host for host in gateway["allowed_hosts"]) or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", gateway["project_id"])):
        raise ValueError("pinned served result scope required")
    parsed = urlsplit(gateway["url"])
    route = f"/engineering-insights/v1/projects/{gateway['project_id']}/results"
    if (parsed.scheme != "https" or parsed.hostname not in gateway["allowed_hosts"] or
            parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment or
            parsed.path not in (route, "/api" + route) or
            parse_qs(parsed.query, keep_blank_values=True) != {
                "view": ["business_context"], "product_id": [gateway["product_id"]],
                "as_of": [gateway["as_of"]], "limit": ["100"]} or
            not gateway["authorization"].startswith("Bearer ") or not gateway["authorization"][7:]):
        raise ValueError("pinned authorized served result URL required")
    if any(not isinstance(update_id, str) or not update_id or
           not isinstance(reference, dict) or set(reference) != set(REFERENCE_FIELDS) or
           any(not isinstance(value, str) or not value for value in reference.values()) or
           reference["tenant_id"] != gateway["tenant_id"] or reference["project_id"] != gateway["project_id"]
           for update_id, reference in bindings.items()):
        raise ValueError("served references differ from selected native scope")
    return gateway, bindings


def collect(config, frozen, revision, read=native_source.gateway_read,
            clock=lambda: datetime.now(timezone.utc), timer=time.monotonic):
    gateway, bindings = selection(config, revision)
    if not isinstance(frozen, dict) or not isinstance(frozen.get("updates"), list):
        raise ValueError("pinned served result source and frozen updates required")
    updates = {item["update_id"]: item for item in frozen["updates"]}
    if (len(updates) != len(frozen["updates"]) or not set(bindings) <= set(updates) or
            any(not isinstance(reference, dict) or set(reference) != set(REFERENCE_FIELDS) or
                any(not isinstance(value, str) or not value for value in reference.values()) or
                reference["tenant_id"] != gateway["tenant_id"] or
                reference["project_id"] != gateway["project_id"] or
                reference != updates[update_id].get("result_ref") or
                reference["record_revision"] != updates[update_id]["revision"]
                for update_id, reference in bindings.items())):
        raise ValueError("served references differ from frozen native updates")
    started = timer()
    observed, digest = read(gateway["url"], gateway["authorization"], gateway["allowed_hosts"])
    first_seconds = timer() - started
    read_at = clock()
    started = timer()
    confirmation, confirm_digest = read(gateway["url"], gateway["authorization"], gateway["allowed_hosts"])
    confirmation_seconds = timer() - started
    if any(not math.isfinite(elapsed) or elapsed < 0 for elapsed in (first_seconds, confirmation_seconds)):
        raise ValueError("served result query duration is unavailable")
    if observed != confirmation or digest != confirm_digest:
        raise ValueError("served result changed during independent readback")
    if (not isinstance(observed, dict) or observed.get("schema_version") != "results/1.0" or
            observed.get("view") != "business_context" or observed.get("coverage") != "complete" or
            observed.get("project_id") != gateway["project_id"] or
            observed.get("product_id") != gateway["product_id"] or
            observed.get("dataset_version") != gateway["dataset_version"] or
            observed.get("as_of") != gateway["as_of"] or
            observed.get("next_cursor") is not None or
            not isinstance(observed.get("contexts"), list) or
            not re.fullmatch(r"[0-9a-f]{64}", str(digest)) or
            not isinstance(read_at, datetime) or read_at.tzinfo is None):
        raise ValueError("served result is incomplete or differs from pinned snapshot")
    observed_refs = []
    for context in observed["contexts"]:
        if (not isinstance(context, dict) or not isinstance(context.get("product_refs"), list) or
                not isinstance(context.get("subject_ref"), dict) or
                any(not isinstance(context["subject_ref"].get(field), str) or not context["subject_ref"][field]
                    for field in REFERENCE_FIELDS)):
            raise ValueError("served result has invalid references")
        if any(isinstance(ref, dict) and ref.get("record_type") == "product" and
               ref.get("record_id") == gateway["product_id"] and
               ref.get("tenant_id") == gateway["tenant_id"] and
               ref.get("project_id") == gateway["project_id"] for ref in context["product_refs"]):
            observed_refs.append(context["subject_ref"])
    if len(observed_refs) != len({tuple(ref.get(key) for key in REFERENCE_FIELDS) for ref in observed_refs}):
        raise ValueError("served result has duplicate or invalid references")
    reads = [{"update_id": update_id, "revision": updates[update_id]["revision"],
              "authorized": True, "read_at": read_at.astimezone(timezone.utc).isoformat(),
              "observer": "authenticated-insights-results-reader", "evidence_ref": "sha256:" + digest}
             for update_id, reference in bindings.items()
             if reference in observed_refs and _instant(updates[update_id]["source_at"]) <= read_at]
    return {"scope": "independent-served-result-measurement", "source_revision": revision,
            "dataset_version": gateway["dataset_version"], "reads": reads,
            "query_seconds": [first_seconds, confirmation_seconds], "response_sha256": digest}
