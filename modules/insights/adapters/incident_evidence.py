"""Explicit causal incident reports carried by the existing scoped CI publisher."""

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from .source import envelope, reference


VALIDATOR = Draft202012Validator(json.loads(
    (Path(__file__).resolve().parents[1] / "schemas/incident-report-v1.json").read_text()),
    format_checker=FormatChecker())


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def validate(report, context):
    if not VALIDATOR.is_valid(report):
        raise ValueError("malformed_report")
    if any(report[key] != context.get(key) for key in (
            "subject_sha", "run_id", "run_attempt", "job_id", "source_system", "source_scope")):
        raise ValueError("report_subject_mismatch")
    start, end = (instant(report["coverage"][key]) for key in ("start", "end"))
    observed = instant(report["observed_at"])
    if not timedelta(0) < end - start <= timedelta(days=90) or not end <= observed <= instant(context["produced_at"]):
        raise ValueError("malformed_report")
    seen = set()
    for incident in report["incidents"]:
        caused = incident["caused_by_deployment_ref"]
        if any(caused[key] != context[key] for key in ("tenant_id", "project_id", "source_connection_id")):
            raise ValueError("report_subject_mismatch")
        started = instant(incident["started_at"])
        restored = incident["restored_at"]
        if (not start <= started < end or incident["incident_id"] in seen
                or restored is not None and not started <= instant(restored) <= observed):
            raise ValueError("malformed_report")
        seen.add(incident["incident_id"])
    return report


def records(document, source_evidence):
    details = document.get("report_details") or {}
    report = details.get("incident_report")
    if report is None:
        return []
    if (details.get("gaps") or (details.get("descriptor") or {}).get("format") != "incident-report"
            or not document.get("evidence_only") or document.get("selection") or document.get("results")):
        raise ValueError("incident report cannot claim tests or unavailable evidence")
    validate(report, document | {"job_id": details["job_id"]})
    digest = document["report"]["sha256"]
    revision = source_evidence["record_revision"]
    shared = {"source_system": report["source_system"], "source_scope": report["source_scope"],
              "environment": report["environment"], "observed_at": report["observed_at"],
              "evidence_ref": reference(source_evidence), "report": document["report"]}
    result = []
    for incident in report["incidents"]:
        key = hashlib.sha256(json.dumps([report["source_scope"], report["environment"], incident["incident_id"]]).encode()).hexdigest()
        result.append({**envelope(document, "deployment_incident", key, revision), **shared, **incident})
    # The explicit source assertion is retained even when false. Neither an
    # empty report nor successful CI creates complete incident coverage.
    result.append({**envelope(document, "delivery_coverage", "incidents/" + digest, revision),
                   **shared, "feed": "incidents", **report["coverage"]})
    return result
