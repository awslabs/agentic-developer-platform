"""Index native investigation findings; retain provider conclusions as claims."""

import json
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy import select

from l5_services.models.evidence import AssessmentResult
from l5_services.models.finding import Finding
from l5_services.models.result import ResultDetail

INDEX_VERSION = 2
SUPPORTED_RESOLUTIONS = frozenset({"confirmed", "ruled_in_as_cause"})


def supported_finding(payload):
    """Recognize explicit AWS conclusions; never promote prose or unknown statuses."""
    return (payload.get("validation") == "supported"
            and payload.get("devops", {}).get("resolution") in SUPPORTED_RESOLUTIONS)


def previous_index_payload(payload):
    """Exact v1 projection, used only to verify a retained index before upgrading it."""
    native = payload.get("devops", {})
    resolution = native.get("resolution")
    validation = {"ruled_out": "contradicted", "confirmed": "supported"}.get(resolution, "unverified")
    if resolution is None and native.get("finding_type") == "hypothesis":
        validation = "candidate"
    return {**payload, "validation": validation}


def _text(value, limit, *, optional=False):
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("invalid native finding text")
    return value


def _strings(value):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("invalid native finding references")
    return [_text(item, 2000) for item in value]


def investigation_findings(run, result_id, collected, reference):
    """Use the latest dated observation of each native finding, independent of page order."""
    records = collected.get("journal_records", [])
    if not isinstance(records, list) or len(records) > 10000:
        raise ValueError("invalid investigation journal")
    latest, seen = {}, {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("invalid investigation journal record")
        if record.get("recordType") != "finding":
            continue
        if (record.get("agentSpaceId") != run.admission["native_space_ref"]["record_id"]
                or record.get("executionId") != run.native_job_ref["record_id"]):
            raise ValueError("finding belongs to another investigation")
        record_id = _text(record.get("recordId"), 255)
        observed_at = _text(record.get("createdAt"), 64)
        observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        if observed.tzinfo is None:
            raise ValueError("native finding timestamp requires a timezone")
        content = record.get("content")
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except (ValueError, RecursionError):
                raise ValueError("invalid native finding content") from None
        if not isinstance(content, dict) or content.get("type", "finding") != "finding":
            raise ValueError("invalid native finding content")
        if record_id in seen and seen[record_id] != record:
            raise ValueError("conflicting native journal record")
        seen[record_id] = record
        native_id = _text(content.get("id", record_id), 255)
        previous = latest.get(native_id)
        if previous is not None:
            if observed == previous[0] and content != previous[2]:
                raise ValueError("conflicting native finding observations")
            if (observed, record_id) <= (previous[0], previous[1]["recordId"]):
                continue
        latest[native_id] = observed, record, content

    findings = []
    for native_id, (_, record, content) in sorted(latest.items()):
        resolution = _text(content.get("resolution"), 128, optional=True)
        finding_type = _text(content.get("finding_type"), 128, optional=True)
        validation = ("supported" if resolution in SUPPORTED_RESOLUTIONS
                      else "contradicted" if resolution == "ruled_out" else "unverified")
        if resolution is None and finding_type == "hypothesis":
            validation = "candidate"
        native = {"record_id": record["recordId"], "observed_at": record["createdAt"],
                  "supporting_observations": _strings(content.get("supporting_observations")),
                  "related_resources": _strings(content.get("related_resources"))}
        for field, limit in (("description", 10000), ("resolution_reason", 10000),
                             ("resolution", 128), ("finding_type", 128)):
            value = _text(content.get(field), limit, optional=True)
            if value is not None:
                native[field] = value
        payload = {
            "native_id": native_id, "native_job_ref": run.native_job_ref, "kind": "operational_finding",
            "claim": _text(content.get("title", content.get("description")), 10000),
            "provider_severity": _text(content.get("severity", "unknown"), 64),
            "validation": validation,
            # Resource names in provider prose are not authorized Product source references.
            "source_refs": [], "evidence": [reference], "locations": [],
            "assumptions": [], "mitigations": [], "devops": native,
        }
        identity = json.dumps(["devops-finding-v1", run.tenant_id, run.product_id, run.project_id,
                               result_id, native_id], separators=(",", ":"))
        findings.append(Finding(tenant_id=run.tenant_id, result_id=result_id,
                                finding_id=str(uuid5(NAMESPACE_URL, identity)), kind="operational_finding",
                                native_id=native_id, payload=payload))
    return findings


async def reconcile_findings(store, result_id, expected_revision):
    """Repair only the derived index of an authorized, sealed result; no provider calls."""
    from l5_services.devops.results import normalize_investigation_result

    visible = await store.get(result_id)
    run = store.runs[visible["run_id"]]
    if (run.service_id != "devops" or run.origin != "adp_submitted"
            or run.input.get("capability") != "investigation" or visible.get("origin") != "adp_submitted"
            or visible.get("provider_outcome") != "completed"):
        raise HTTPException(409, detail={"code": "findings_not_reconcilable"})
    if expected_revision != visible["revision"]:
        raise HTTPException(412, detail={"code": "stale_revision"})
    detail = await store.session.scalar(select(ResultDetail).where(
        ResultDetail.tenant_id == run.tenant_id, ResultDetail.result_id == result_id)
        .with_for_update().execution_options(populate_existing=True))
    raw = await store.session.get(AssessmentResult, (run.tenant_id, result_id))
    try:
        index_fields = {"finding_count", "findings_index_version"}
        if (raw is None or raw.run_id != run.run_id or raw.version != expected_revision
                or {key: value for key, value in detail.payload.items() if key not in index_fields}
                != {key: value for key, value in visible.items() if key not in index_fields}):
            raise ValueError("result changed")
        visible = detail.payload
        projected, findings = normalize_investigation_result(
            run, result_id, raw.version, raw.payload,
            datetime.fromisoformat(visible["observed_at"].replace("Z", "+00:00")))
        for field in ("scope", "native_job_ref", "native_task_id", "evidence_ref", "revision", "run_id"):
            if projected.payload[field] != visible.get(field):
                raise ValueError("stored evidence does not match the result")
        existing = (await store.session.scalars(select(Finding).where(
            Finding.tenant_id == run.tenant_id, Finding.result_id == result_id))).all()
        expected = {finding.finding_id: finding for finding in findings}
        index_version = visible.get("findings_index_version")
        if index_version not in {None, 1, INDEX_VERSION}:
            raise ValueError("unsupported finding index version")
        if any(row.finding_id not in expected
               or row.payload != (previous_index_payload(expected[row.finding_id].payload)
                                  if index_version in {None, 1} else expected[row.finding_id].payload)
               or row.kind != expected[row.finding_id].kind or row.native_id != expected[row.finding_id].native_id
               for row in existing):
            raise ValueError("existing finding index differs from retained evidence")
        if visible.get("finding_count") not in {0, len(findings)}:
            raise ValueError("existing finding count conflicts")
    except (ValueError, KeyError, TypeError, AttributeError):
        await store.session.rollback()
        raise HTTPException(409, detail={"code": "findings_evidence_conflict"}) from None
    present = {row.finding_id for row in existing}
    updated = 0
    for row in existing:
        payload = expected[row.finding_id].payload
        if row.payload != payload:
            row.payload = payload
            updated += 1
    store.session.add_all(row for row in findings if row.finding_id not in present)
    # Result revision seals the native assessment. Index repair leaves the assessment,
    # artifact digest, run, costs, publications and existing triage decisions intact.
    detail.payload = {**visible, "finding_count": len(findings), "findings_index_version": INDEX_VERSION}
    await store.session.commit()
    return {"result_id": result_id, "revision": expected_revision, "finding_count": len(findings),
            "findings_index_version": INDEX_VERSION, "added_findings": len(findings) - len(existing),
            "updated_findings": updated}
