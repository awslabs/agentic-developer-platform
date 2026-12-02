"""Intrinsic tools only for the exact engine-prepared supervisor Task."""

from fastapi import HTTPException
from sqlalchemy import select

from .models import OrchestrationFlow
from .supervisor_contract import PERSONA
from .supervisor_models import FlowSupervisor, SupervisorCheck

TOOLS = frozenset({"flow_supervisor.inspect", "flow_supervisor.steer", "flow_supervisor.preview", "flow_supervisor.recover"})


def admitted_supervisor_tools(task):
    inputs = task.get("input_payload", {}).get("inputs", {})
    return TOOLS if task.get("persona") == PERSONA and isinstance(inputs.get("supervisor_check_id"), str) else frozenset()


async def scope_for(db, *, tenant, principal, check_id, task_id=None, lock=False):
    from .supervisor import current_scope, live_scope

    check = await db.get(SupervisorCheck, check_id)
    if not check or check.org_id != tenant or principal != "human:" + check.owner_id:
        raise HTTPException(403, "Supervisor check ownership refused")
    query = select(OrchestrationFlow).where(OrchestrationFlow.id == check.flow_id, OrchestrationFlow.org_id == tenant)
    flow = await db.scalar(query.with_for_update(nowait=True) if lock else query)
    query = select(FlowSupervisor).where(FlowSupervisor.flow_id == check.flow_id, FlowSupervisor.org_id == tenant)
    supervisor = await db.scalar(query.with_for_update(nowait=True) if lock else query)
    await db.refresh(check)
    if (
        not flow
        or not supervisor
        or not supervisor.enabled
        or supervisor.owner_id != check.owner_id
        or supervisor.active_check_id != check.id
        or supervisor.revision != check.setting_revision
        or check.completed_at is not None
        or check.status not in {"prepared", "admission_pending", "checking"}
        or (task_id is not None and (check.task_id != task_id or check.status != "checking"))
    ):
        raise HTTPException(403, "Supervisor authority changed")
    scope = current_scope if task_id is not None else live_scope
    admission = await scope(db, flow, supervisor)
    if admission is None or admission.plan_version != check.plan_version:
        raise HTTPException(403, "Supervisor plan authority unavailable")
    return flow, supervisor, check, admission


async def prepared_tools(db, *, tenant, principal, submit, idempotency_key):
    check_id = submit.get("inputs", {}).get("supervisor_check_id")
    if not isinstance(check_id, str):
        raise HTTPException(403, "Supervisor Task must be prepared by the engine")
    _, _, check, _ = await scope_for(db, tenant=tenant, principal=principal, check_id=check_id)
    if check.submit != submit or idempotency_key != "supervisor-" + check.id:
        raise HTTPException(403, "Supervisor Task differs from prepared check")
    return TOOLS
