"""Keep native code-risk evidence and unqualified test/source claims intact."""
from datetime import UTC
from hashlib import sha256
from uuid import uuid4

from l5_services.devops.code_risk import CONTRACT, final_report, normalized_findings, review_execution, validate_selection
from l5_services.devops.results import evidence_bytes
from l5_services.models.finding import Finding
from l5_services.models.result import ResultDetail


def normalize_code_review_result(run, result_id, version, collected, now):
    native = run.native_job_ref
    task = collected.get("task") or {}
    eligibility = run.admission.get("release_eligibility") or {}
    selection = eligibility.get("code_review") or {}
    try:
        execution = review_execution(task, collected.get("execution_lookup"))
    except ValueError:
        raise ValueError("code review result differs from accepted native task") from None
    if (collected.get("kind") != "devops_code_risk_review" or selection.get("contract") != CONTRACT
            or native is None or collected.get("native_job_ref") != native
            or task.get("taskId") != native["record_id"] or native["record_revision"] != task.get("taskId")
            or collected.get("native_task_id") != task.get("taskId")
            or collected.get("native_execution_id") != execution
            or task.get("status") != "COMPLETED" or task.get("taskType") != "RELEASE_READINESS_REVIEW"
            or task.get("agentSpaceId") != run.admission["native_space_ref"]["record_id"]
            or collected.get("review_request") != selection
            or not validate_selection(selection, run.input["devops_input"], eligibility.get("native_association") or {})
            or collected.get("coverage") != "unknown" or collected.get("verification", {}).get("status") != "unqualified"):
        raise ValueError("code review result differs from accepted native task")
    observed = final_report(collected.get("journal_records") or [], space_id=task["agentSpaceId"], execution_id=execution)
    if observed != collected.get("native_report"):
        raise ValueError("code review report differs from native journal evidence")
    raw_findings = normalized_findings(observed["report"], repository_ref=run.manifest["repository_ref"])
    if raw_findings != collected.get("findings") or len(raw_findings) != collected.get("finding_count"):
        raise ValueError("code review findings differ from native report")
    encoded = evidence_bytes(collected)
    reference = {"artifact_id": f"readback-{result_id}", "version": str(version), "sha256": sha256(encoded).hexdigest(),
                 "media_type": "application/json", "bytes": len(encoded)}
    findings = []
    for raw in raw_findings:
        payload = {key: raw[key] for key in ("native_id", "kind", "claim", "provider_severity", "validation", "source_refs", "locations")}
        payload.update(native_job_ref=native, evidence=[reference], assumptions=[], mitigations=[])
        findings.append(Finding(tenant_id=run.tenant_id, result_id=result_id, finding_id=str(uuid4()),
                                kind=raw["kind"], native_id=raw["native_id"], payload=payload))
    projection = {"result_id": result_id, "run_id": run.run_id, "scope": run.admission["scope"], "revision": version,
                  "service_id": "devops", "origin": "adp_submitted", "admission": run.admission,
                  "native_job_ref": native, "native_task_id": task["taskId"], "native_execution_id": execution,
                  "observed_at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                  "coverage": "unknown", "coverage_mode": "code_change_review", "provider_outcome": "completed",
                  "finding_count": len(findings), "evidence_ref": reference, "costs": [{"kind": "unknown", "currency": "USD"}],
                  "code_review": {"contract": CONTRACT, "request": selection, "recommended_action": observed["report"]["recommendedAction"],
                                  "verification": collected["verification"]}}
    return ResultDetail(tenant_id=run.tenant_id, result_id=result_id, payload=projection), findings
