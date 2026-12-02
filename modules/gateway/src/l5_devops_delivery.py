"""Observe one developer Task, then reuse ADP's existing exact-head merge gate."""

from copy import deepcopy

from fastapi import HTTPException

from src.l5_continuation_context import digest


async def observe(backend, job, run, selected, saved):
    from src.agentauth.task_repository_ci import observe as observe_ci
    from src.agentauth.task_repository_merge import advance as merge
    from src.agentauth.task_repository_publication import observe_task_change
    from src.l5_devops_remediation import authority, leased, repository
    from src.l5_task_evidence import task_evidence

    frozen, expected = await repository(backend, run, selected)
    if frozen != saved["repository"]:
        raise HTTPException(409, detail={"code": "devops_remediation_repository_changed"})

    async def authorize_read():
        await authority(backend, job)
        current, _ = await repository(backend, run, selected)
        if current != frozen:
            raise HTTPException(409, detail={"code": "devops_remediation_repository_changed"})

    async def authorize():
        await authority(backend, job, effects=True)
        current, _ = await repository(backend, run, selected, effects=True)
        if current != frozen:
            raise HTTPException(409, detail={"code": "devops_remediation_repository_changed"})

    if saved.get("merge", {}).get("state") == "merged":
        from src.l5_devops_recovery import observe_recovery

        recovery = await observe_recovery(backend, run, selected, saved, authorize_read)
        saved = {**saved, "recovery": recovery, "stage": "recovered" if recovery["state"] == "verified" else "recovery"}
        return saved, "complete" if recovery["state"] == "verified" else "blocked" if recovery["state"] == "blocked" else "waiting"
    observed, actual, published, _ = await task_evidence(
        backend.actor,
        run,
        saved["task_id"],
        saved["task_request"],
        expected_repository=expected,
        source_ref=selected["source_ref"],
        artifact_parts=saved["evidence_parts"],
        reconcile_completion=bool(saved.get("completion_reconciliation")),
    )
    reconciled = saved.get("completion_reconciliation")
    if reconciled is not None and observed.get("completion_reconciliation") != reconciled["proof"]:
        raise HTTPException(409, detail={"code": "devops_completion_reconciliation_changed"})
    if observed["state"] in {"failed", "cancelled"} and not reconciled:
        return {**saved, "stage": "remediation_stopped", "reason_code": "devops_remediation_task_" + observed["state"]}, "blocked"
    if observed["state"] != "completed" and not reconciled:
        return {**saved, "stage": "remediation"}, "waiting"
    if actual != frozen or not published or not observed.get("validated_commit"):
        raise HTTPException(409, detail={"code": "devops_remediation_validation_unconfirmed"})
    workflow = saved.get("merge_workflow")
    if not workflow:
        fresh = await observe_task_change(
            db=backend.db, tenant=job.tenant_id, task_id=saved["task_id"], frozen=frozen, receipt=published, reauthorize=authorize_read
        )
        if fresh != published:
            raise HTTPException(409, detail={"code": "devops_remediation_publication_changed"})
        saved = {**saved, "publication": observed["publication"]}
        ci = await observe_ci(
            db=backend.db,
            tenant=job.tenant_id,
            task_id=saved["task_id"],
            frozen=frozen,
            publication=saved["publication"],
            authorize=authorize_read,
            actor=backend.actor,
        )
        saved.update(ci=ci, stage="ci")
        if ci["state"] != "passed":
            return saved, "waiting" if ci["state"] == "pending" else "blocked"
        if selected["delivery_mode"] == "pull_request":
            return {**saved, "stage": "ready_for_review"}, "complete"
        from src.l5_devops_recovery import verify_protected

        await verify_protected(backend, frozen["binding"], selected, observed["validated_commit"], authorize_read)
        await authorize()
        workflow = {
            "plan": {
                "task_id": saved["task_id"],
                "repository": frozen,
                "publication": saved["publication"],
                "operation_key": "devops-merge-" + job.id,
            }
        }
        saved.update(merge_workflow=workflow, stage="merge")
        row = await leased(backend, job)
        row.receipt = deepcopy(saved)
        await backend.db.commit()
    expected_plan = deepcopy(workflow["plan"])

    async def row():
        current = await leased(backend, job)
        if (current.receipt.get("merge_workflow") or {}).get("plan") != expected_plan:
            raise HTTPException(409, detail={"code": "devops_remediation_merge_changed"})
        return current

    async def claim(status, proof):
        await authorize()
        current = await row()
        receipt = deepcopy(current.receipt)
        if receipt["merge_workflow"].get("attempted"):
            await backend.db.commit()
            return False
        receipt["merge_workflow"].update(attempted=True, evidence=proof, plan_sha256=digest(expected_plan))
        receipt["merge"] = status
        current.receipt = receipt
        await backend.db.commit()
        return True

    async def record(status, *, after_attempt=False):
        current = await row()
        receipt = deepcopy(current.receipt)
        if (
            status is not None
            and receipt.get("merge", {}).get("state") != "merged"
            and (not receipt["merge_workflow"].get("attempted") or after_attempt)
        ):
            receipt["merge"] = {key: value for key, value in status.items() if key != "ci"}
            if status.get("ci") is not None:
                receipt["ci"] = status["ci"]
            if status["state"] == "merged":
                receipt["merge_workflow"]["attempted"] = True
            current.receipt = receipt
        await backend.db.commit()
        return deepcopy(current.receipt)

    result = await merge(
        db=backend.db,
        tenant=job.tenant_id,
        plan=expected_plan,
        attempted=workflow.get("attempted", False),
        prior=saved.get("merge"),
        authorize=authorize,
        authorize_read=authorize_read,
        claim=claim,
        record=record,
        effect_fence=authorize,
        actor=backend.actor,
    )
    state = result.get("merge", {}).get("state")
    if state == "merged":
        return {**result, "stage": "deployment"}, "waiting"
    # Once attempted, the shared adapter only reconciles. A lost response must
    # not strand a possibly completed merge or cause another provider write.
    return {**result, "stage": "merge"}, "blocked" if state == "blocked" else "waiting"
