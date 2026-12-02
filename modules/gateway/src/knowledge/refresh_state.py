"""Bounded Product operation recovery using the existing asset and run authorities."""

from uuid import UUID, uuid5

from sqlalchemy import text


async def reconcile_expired(db, operation):
    run_ids = operation.receipt["run_ids"]
    observed = (
        await db.execute(
            text("""SELECT id, status FROM index_runs
        WHERE id=ANY(CAST(:runs AS uuid[]))"""),
            {"runs": list(run_ids.values())},
        )
    ).all()
    states = {str(row.id): row.status for row in observed}
    if len(states) == len(run_ids) and all(status in {"complete", "partial"} for status in states.values()):
        operation.state = "partial" if "partial" in states.values() else "succeeded"
        return

    for source_id, run_id in run_ids.items():
        if states.get(run_id) in {"complete", "partial"}:
            continue
        attempt_id = str(uuid5(UUID(operation.id), source_id))
        await db.execute(
            text("""UPDATE knowledge_assets
            SET status='failed', last_error='Product Context recovery deadline exceeded', updated_at=NOW(),
                ingestion_attempt_id=NULL, callback_grant_sha256=NULL
            WHERE tenant_id=:tenant AND product_id=:product
              AND metadata->'context_plan'->>'operation_id'=:operation
              AND ingestion_attempt_id=CAST(:attempt AS uuid)
              AND status IN ('registered','queued','indexing')"""),
            {
                "tenant": operation.tenant_id,
                "product": operation.product_id,
                "operation": operation.id,
                "attempt": attempt_id,
            },
        )
        await db.execute(
            text("""UPDATE index_runs SET status='incomplete', completed_at=NOW()
            WHERE id=CAST(:run AS uuid) AND status='running'"""),
            {"run": run_id},
        )
    operation.state = "partial" if any(status in {"complete", "partial"} for status in states.values()) else "failed"
