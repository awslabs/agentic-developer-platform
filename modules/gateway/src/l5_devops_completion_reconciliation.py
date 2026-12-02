"""Owner acceptance of a retained report/publication; no Task or provider writes."""

from copy import deepcopy
from datetime import UTC, datetime

from fastapi import HTTPException

from src.l5_continuation_context import digest
from src.l5_devops_remediation import OPERATION, identifier, repository, scope_authority, selection, status
from src.products.models import Product, ProductOperation, Project


async def reconcile(backend, product_id, project_id, result_id, body):
    from src.agentauth.task_repository_publication import observe_task_change
    from src.l5_task_evidence import task_evidence
    from src.tasks import http

    # Same lock order and current owner/source gates as the normal handoff.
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
        or (job.receipt or {}).get("task_id") != body["task_id"]
    ):
        raise HTTPException(404, detail={"code": "not_found"})
    http.require_flag(http.FLAG_READ)
    if body["apply"]:
        http.require_flag("ADP_TASK_API_ADMISSION_ENABLED")
        http.require_flag("ADP_TASK_API_WORKER_ENABLED")
    run, pinned = await scope_authority(backend, job, effects=True)
    selected = selection(pinned.settings)
    saved = deepcopy(job.receipt or {})
    prior = saved.get("completion_reconciliation")
    if prior:
        if body.get("expected_snapshot") != prior["snapshot"]:
            raise HTTPException(409, detail={"code": "devops_completion_reconciliation_changed"})
        return {"state": "accepted", "snapshot": prior["snapshot"], "remediation": status(job)}
    if (
        job.state != "blocked"
        or saved.get("stage") != "remediation_stopped"
        or saved.get("reason_code") != "devops_remediation_task_failed"
        or job.lease_owner is not None
        or job.lease_until is not None
        or saved.get("merge_workflow")
        or saved.get("merge")
        or saved.get("publication")
    ):
        raise HTTPException(409, detail={"code": "devops_completion_not_reconcilable"})
    frozen, expected = await repository(backend, run, selected, effects=True)
    if frozen != saved["repository"]:
        raise HTTPException(409, detail={"code": "devops_remediation_repository_changed"})

    async def read():
        return await task_evidence(
            backend.actor,
            run,
            saved["task_id"],
            saved["task_request"],
            expected_repository=expected,
            source_ref=selected["source_ref"],
            artifact_parts=saved["evidence_parts"],
            reconcile_completion=True,
        )

    observed, actual, published, _ = await read()
    proof = observed.get("completion_reconciliation")
    if not proof or actual != frozen or not published or not observed.get("validated_commit"):
        raise HTTPException(409, detail={"code": "devops_completion_proof_unconfirmed"})

    async def reauthorize():
        await scope_authority(backend, job, effects=True)
        current, _ = await repository(backend, run, selected, effects=True)
        if current != frozen:
            raise HTTPException(409, detail={"code": "devops_remediation_repository_changed"})

    fresh = await observe_task_change(
        db=backend.db, tenant=run.tenant_id, task_id=saved["task_id"], frozen=frozen, receipt=published, reauthorize=reauthorize
    )
    if fresh != published or await read() != (observed, actual, published, expected):
        raise HTTPException(409, detail={"code": "devops_completion_reconciliation_changed"})
    snapshot = digest({"operation_id": job.id, "request_hash": job.request_hash, "receipt": saved, "proof": proof})
    if not body["apply"]:
        return {
            "state": "ready",
            "snapshot": snapshot,
            "task_id": saved["task_id"],
            "task_state": "failed",
            "task_resumed": False,
            "publication": observed["publication"],
            "report_summary": proof["report"]["summary"],
        }
    if body.get("expected_snapshot") != snapshot:
        raise HTTPException(409, detail={"code": "devops_completion_reconciliation_changed"})
    await reauthorize()
    job.receipt = {
        **saved,
        "stage": "ci",
        "completion_reconciliation": {
            "snapshot": snapshot,
            "proof": proof,
            "accepted_at": datetime.now(UTC).isoformat(),
            "actor_id": backend.actor.user_id,
            "original_stop": {"stage": saved["stage"], "reason_code": saved["reason_code"]},
        },
    }
    job.receipt.pop("reason_code", None)
    job.state, job.retry_at, job.updated_at = "waiting", None, datetime.now(UTC)
    await backend.db.commit()
    return {"state": "accepted", "snapshot": snapshot, "remediation": status(job)}
