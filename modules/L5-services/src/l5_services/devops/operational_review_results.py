"""Durable Results/Finding projection for a verified native operational review."""

from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from l5_services.devops.results import evidence_bytes
from l5_services.models.evidence import AssessmentResult
from l5_services.models.finding import Finding
from l5_services.models.result import ResultDetail


async def store_result(db, run, review, collected, now):
    existing = await db.scalar(select(AssessmentResult).where(
        AssessmentResult.tenant_id == run.tenant_id, AssessmentResult.run_id == run.run_id, AssessmentResult.version == 1))
    if existing is not None:
        return existing.result_id
    result_id = str(uuid5(NAMESPACE_URL, "devops-operational-review:" + run.tenant_id + ":" + run.run_id))
    collected = {**collected, "native_job_ref": run.native_job_ref}
    encoded = evidence_bytes(collected)
    reference = {"artifact_id": "readback-" + result_id, "version": "1", "sha256": sha256(encoded).hexdigest(),
                 "media_type": "application/json", "bytes": len(encoded)}
    recommendations = collected["operational_recommendations"]
    db.add(AssessmentResult(tenant_id=run.tenant_id, result_id=result_id, run_id=run.run_id, version=1, payload=collected))
    await db.flush()
    for recommendation in recommendations:
        native_id = recommendation["recommendationId"]
        payload = {"native_id": native_id, "native_job_ref": run.native_job_ref, "kind": "operational_finding",
            "claim": recommendation.get("title") or recommendation.get("description") or "AWS operational recommendation",
            "provider_severity": recommendation.get("priority", "unknown"), "validation": "unverified",
            "source_refs": [], "evidence": [reference], "locations": [], "assumptions": [], "mitigations": [],
            "devops": {"review_id": review.review_id, "recommendation": recommendation,
                       "finding_type": "operational_recommendation"}}
        db.add(Finding(tenant_id=run.tenant_id, result_id=result_id,
            finding_id=str(uuid5(NAMESPACE_URL, result_id + ":" + native_id)),
            kind="operational_finding", native_id=native_id, payload=payload))
    projection = {"result_id": result_id, "run_id": run.run_id, "scope": run.admission["scope"],
        "revision": 1, "service_id": "devops", "origin": "adp_submitted", "admission": run.admission,
        "native_job_ref": run.native_job_ref, "native_task_id": collected["task"]["taskId"],
        "observed_at": now.isoformat(), "coverage": "unknown", "coverage_mode": "native_observation",
        "provider_outcome": "completed", "finding_count": len(recommendations), "evidence_ref": reference,
        "costs": [{"kind": "unknown", "currency": "USD"}], "operational_review": {
            "review_id": review.review_id, "name": review.name, "native_asset_ref": review.native_asset_ref,
            "native_trigger_id": collected["native_trigger_id"], "definition_hash": review.definition_hash}}
    db.add(ResultDetail(tenant_id=run.tenant_id, result_id=result_id, payload=projection))
    return result_id
