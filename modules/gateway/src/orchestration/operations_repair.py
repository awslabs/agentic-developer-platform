"""Record repair merges in the existing execution journal and derive current pins."""

import re

from sqlalchemy import select

from .models import OrchestrationAction, OrchestrationExecution


async def repair_revisions(session, *, node_id, org_id, plan_version, cycle, pins):
    if pins is None:
        return None
    rows = (
        await session.scalars(
            select(OrchestrationAction)
            .join(OrchestrationExecution, OrchestrationAction.execution_id == OrchestrationExecution.id)
            .where(
                OrchestrationAction.org_id == org_id,
                OrchestrationExecution.org_id == org_id,
                OrchestrationExecution.node_id == node_id,
                OrchestrationExecution.accepted_plan_version == plan_version,
                OrchestrationExecution.cycle == cycle,
                OrchestrationAction.kind == "operations_repair_merge",
                OrchestrationAction.status == "succeeded",
            )
            .order_by(OrchestrationAction.created_at)
        )
    ).all()
    result = dict(pins)
    for row in rows:
        sha = (row.detail or {}).get("merge_sha")
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
            result.update(source_revision=sha, definition_revision=sha)
    return result


async def record_repair_merge(session, assignment, *, pull_number, head, merged):
    from src.agentauth.github_operations import OperationRefusedError

    if merged.get("merged") is not True:
        return
    sha = merged.get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise OperationRefusedError("repair merge receipt unavailable")
    execution = await session.scalar(
        select(OrchestrationExecution)
        .where(
            OrchestrationExecution.org_id == assignment.tenant_id,
            OrchestrationExecution.node_id == assignment.node_id,
            OrchestrationExecution.accepted_plan_version == assignment.accepted_plan_version,
            OrchestrationExecution.cycle == assignment.attempt,
        )
        .with_for_update()
    )
    if execution is None or execution.status in {"concluded", "superseded"} or execution.claim_generation != assignment.claim_generation:
        raise OperationRefusedError("repair execution changed")
    key = f"operations-repair:{pull_number}:{head}"
    prior = await session.scalar(
        select(OrchestrationAction).where(
            OrchestrationAction.org_id == assignment.tenant_id,
            OrchestrationAction.execution_id == execution.id,
            OrchestrationAction.operation_key == key,
        )
    )
    if prior is not None:
        if (prior.detail or {}).get("merge_sha") != sha:
            raise OperationRefusedError("repair merge identity changed")
        return
    session.add(
        OrchestrationAction(
            org_id=assignment.tenant_id,
            execution_id=execution.id,
            operation_key=key,
            kind="operations_repair_merge",
            status="succeeded",
            attempt=1,
            detail={
                "pull_number": pull_number,
                "head": head,
                "merge_sha": sha,
                "run_id": assignment.invocation_id,
                "claim_generation": assignment.claim_generation,
            },
            receipt_ref=f"github/{assignment.repository}/pull/{pull_number}",
        )
    )
    await session.flush()
