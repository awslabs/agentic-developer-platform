"""Explicitly resume only an untouched handoff skipped by the old finding index."""

from datetime import UTC, datetime

from fastapi import HTTPException
from l5_services.devops.findings import INDEX_VERSION, supported_finding
from l5_services.models.finding import Finding
from l5_services.models.result import ResultDetail
from sqlalchemy import select

from src.l5_continuation_context import aware, digest
from src.l5_devops_remediation import OPERATION, identifier, scope_authority, status
from src.products.models import Product, ProductOperation, Project


async def resume(backend, product_id, project_id, result_id):
    # Same lifecycle lock order as normal admission. No native/Task call or
    # deadline extension occurs here; the ordinary worker rechecks every gate.
    for model, key in ((Product, product_id), (Project, project_id)):
        if await backend.db.get(model, (backend.actor.org_id, key), with_for_update=True, populate_existing=True) is None:
            raise HTTPException(404, detail={"code": "not_found"})
    store = await backend.result_store(product_id, project_id, "devops")
    result = await store.get(result_id)
    run = store.runs[result["run_id"]]
    job = await backend.db.get(ProductOperation, (run.tenant_id, identifier(run.tenant_id, run.run_id)), with_for_update=True, populate_existing=True)
    if (
        job is None
        or job.operation != OPERATION
        or job.actor_id != backend.actor.user_id
        or (job.product_id, job.project_id, job.request.get("result_id")) != (product_id, project_id, result_id)
        or job.request_hash != digest(job.request)
    ):
        raise HTTPException(404, detail={"code": "not_found"})
    await scope_authority(backend, job, effects=True)
    detail = await backend.db.get(ResultDetail, (run.tenant_id, result_id), populate_existing=True)
    if detail is None or detail.payload.get("findings_index_version") != INDEX_VERSION:
        raise HTTPException(409, detail={"code": "devops_findings_reconciliation_required"})
    marker = {"result_id": result_id, "findings_index_version": INDEX_VERSION}
    if (job.receipt or {}).get("findings_recovery") == marker:
        # A repeated request observes the same operation, including a Task that
        # has since started. It can never restart a blocked/failed Task.
        return status(job)
    if (
        job.state != "complete"
        or job.receipt != {"stage": "not_required", "reason_code": "no_confirmed_findings"}
        or job.lease_owner is not None
        or job.lease_until is not None
        or aware(job.expires_at) <= datetime.now(UTC)
    ):
        raise HTTPException(409, detail={"code": "devops_remediation_not_reconcilable"})
    findings = (await backend.db.scalars(select(Finding).where(Finding.tenant_id == run.tenant_id, Finding.result_id == result_id))).all()
    if not any(supported_finding(f.payload) for f in findings):
        raise HTTPException(409, detail={"code": "devops_no_supported_findings"})
    job.state = "queued"
    job.receipt = {"stage": "queued", "findings_recovery": marker}
    job.retry_at = None
    job.updated_at = datetime.now(UTC)
    await backend.db.commit()
    return status(job)
