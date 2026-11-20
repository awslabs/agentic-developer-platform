"""Preserve CI selection, measured attempts and explicitly missing producers."""

import hashlib
import json

from .source import check, envelope, reference


def normalize(document, *, tenant_id, project_id, source_connection_id):
    check(document, "ci", tenant_id=tenant_id, project_id=project_id,
          source_connection_id=source_connection_id)
    selection = document["selection"]
    results = document["results"]
    if len({(item["test_id"], item["attempt"]) for item in results}) != len(results):
        raise ValueError("duplicate test attempt")
    if any(item["test_id"] not in selection for item in results):
        raise ValueError("result missing from selection")
    coverage = document.get("coverage")
    if coverage and coverage["covered"] > coverage["total"]:
        raise ValueError("coverage exceeds total")

    subject = document["subject_sha"]
    run_id = f'{document["run_id"]}/{document["run_attempt"]}'
    revision = f'{subject}/{run_id}'
    report = document["report"]
    snapshot = {"artifact_id": f'{run_id}/selection', "version_id": revision,
                "sha256": hashlib.sha256(json.dumps(selection, separators=(",", ":")).encode()).hexdigest()}
    run = {**envelope(document, "test_run", run_id, revision),
           "source_run_id": document["run_id"], "source_attempt": document["run_attempt"],
           "source_revision": subject, "environment": "test", "execution_status": "completed",
           "started_at": None, "ended_at": document["produced_at"],
           "selection_status": "complete", "catalog_snapshot": None,
           "requirements_snapshot": None, "selection_snapshot": snapshot}
    records = [run]
    for test_id in selection:
        definition = {**envelope(document, "test_definition", test_id, subject),
                      "event_time": document["test_source_time"], "ingested_at": document["test_source_time"],
                      "name": test_id, "source_path": test_id.split(".")[0],
                      "selector": test_id, "framework": "unittest", "layer": "check",
                      "source_revision": subject}
        planned = {**envelope(document, "run_test", f'{run_id}/{test_id}', revision),
                   "run_ref": reference(run), "test_ref": reference(definition),
                   "instance_id": "default", "parameter_digest": None, "required": True,
                   "scenario_refs": [], "criterion_refs": [], "requirement_binding": "unknown"}
        records.extend((definition, planned))
        for item in (result for result in results if result["test_id"] == test_id):
            records.append({**envelope(document, "test_result",
                                       f'{planned["record_id"]}/{item["attempt"]}', revision),
                            "run_test_ref": reference(planned), "attempt": item["attempt"],
                            "outcome": item["outcome"], "started_at": None,
                            "ended_at": document["produced_at"], "duration_ms": None,
                            "failure_category": None, "artifact_refs": [report]})

    records.append({**envelope(document, "source_evidence", run_id, revision),
                    "schema_version": "source-evidence-v1", "subject_sha": subject,
                    "report": report, "coverage": coverage,
                    "fixture_results": document.get("fixture_results", []),
                    "deployment": document.get("deployment"), "incident": document.get("incident")})
    return records


def query(records, subject_sha, *, tenant_id, project_id):
    if not subject_sha or not tenant_id or not project_id:
        raise ValueError("a subject and authorized tenant/Project are required")
    selected = [record for record in records
                if record["tenant_id"] == tenant_id and record["project_id"] == project_id
                and (record.get("subject_sha") == subject_sha
                     or record.get("record_type") == "test_run"
                     and record.get("source_revision") == subject_sha
                     or record.get("record_type") in ("run_test", "test_result")
                     and record["record_revision"].startswith(subject_sha + "/"))]
    evidence = [record for record in selected if record["record_type"] == "source_evidence"]
    planned = [record for record in selected if record["record_type"] == "run_test"]
    results = [record for record in selected if record["record_type"] == "test_result"]
    completed = {tuple(reference(item["run_test_ref"]).values()) for item in results}
    unrun = [item for item in planned if tuple(reference(item).values()) not in completed]
    gaps = []
    if not evidence:
        gaps.append("ci_producer_missing")
    elif any(item["coverage"] is None for item in evidence):
        gaps.append("coverage_missing")
    if unrun:
        gaps.append("test_results_missing")
    if not evidence or any(item["deployment"] is None for item in evidence):
        gaps.append("deployment_missing")
    if not evidence or any(item["incident"] is None or item["incident"]["restored_at"] is None
                           for item in evidence):
        gaps.append("incident_restoration_missing")
    if evidence:
        gaps.append("native_requirements_export_missing")
    return {"runs": [item for item in selected if item["record_type"] == "test_run"],
            "results": results, "unrun": unrun,
            "coverage": [item["coverage"] for item in evidence if item["coverage"] is not None],
            "production_deployments": (sum(item["deployment"]["environment"] == "production"
                                           for item in evidence) if evidence
                                       and all(item["deployment"] is not None for item in evidence) else None),
            "restored_incidents": (len(evidence) if evidence and all(
                item["incident"] is not None and item["incident"]["restored_at"] is not None
                for item in evidence) else None),
            "gaps": gaps}
