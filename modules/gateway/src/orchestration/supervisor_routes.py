"""Human opt-in and tenant-scoped supervisor activity for any delivery flow."""

import json
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.access_control import AccessControl
from src.admin.config import Permission
from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.human_control import authorize_human_session
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext

from .models import OrchestrationDecision, OrchestrationFlow, OrchestrationNode
from .supervisor_contract import DEFAULT_MODEL, PERSONA, schedule_state
from .supervisor_models import FlowSupervisor, SupervisorCheck, SupervisorGuidance
from .supervisor_readiness import readiness

router = APIRouter()
User = Annotated[TokenContext, Depends(get_current_user)]
DB = Annotated[AsyncSession, Depends(get_db)]


class Setting(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    expected_revision: int = Field(ge=0, strict=True)


async def flow_for(db, user, flow_id, *, permission, write=False):
    await AccessControl(db).check_permission(user, permission, target_org_id=user.org_id)
    query = select(OrchestrationFlow).where(OrchestrationFlow.id == flow_id, OrchestrationFlow.org_id == user.org_id)
    flow = await db.scalar(query.with_for_update() if write else query)
    if flow is None:
        raise HTTPException(404, "Flow not found")
    return flow


async def view(db, flow):
    from src.shared.models.persona_models import PersonaModelPreference, PersonaPlatformDefault

    supervisor = await db.scalar(select(FlowSupervisor).where(FlowSupervisor.flow_id == flow.id, FlowSupervisor.org_id == flow.org_id))
    states = list(
        await db.scalars(
            select(OrchestrationNode.state).where(
                OrchestrationNode.flow_id == flow.id,
                OrchestrationNode.org_id == flow.org_id,
                OrchestrationNode.state != "superseded",
            )
        )
    )
    complete = bool(states) and all(state in {"passed", "waived"} for state in states)
    selected = None
    if supervisor:
        selected = await db.scalar(
            select(PersonaModelPreference.canonical_model_id).where(
                PersonaModelPreference.org_id == flow.org_id,
                PersonaModelPreference.principal_kind == "human",
                PersonaModelPreference.principal_id == supervisor.owner_id,
                PersonaModelPreference.persona_key == PERSONA,
            )
        )
    if selected is None:
        default = await db.get(PersonaPlatformDefault, PERSONA)
        selected = default.canonical_model_id if default else DEFAULT_MODEL
    enabled = bool(supervisor and supervisor.enabled)
    eligible = enabled and not flow.execution_paused and not complete and not flow.archived_at
    prerequisites = await readiness(db, flow, supervisor) if eligible else None
    ready = prerequisites is None or prerequisites["status"] == "ready"
    upcoming = supervisor.next_check_at if eligible and ready else None
    checks = list(
        await db.scalars(
            select(SupervisorCheck)
            .where(
                SupervisorCheck.flow_id == flow.id,
                SupervisorCheck.org_id == flow.org_id,
            )
            .order_by(SupervisorCheck.created_at.desc())
            .limit(10)
        )
    )
    activities = list(
        await db.scalars(
            select(SupervisorGuidance)
            .join(SupervisorCheck)
            .where(
                SupervisorCheck.flow_id == flow.id,
                SupervisorCheck.org_id == flow.org_id,
                SupervisorGuidance.org_id == flow.org_id,
            )
            .order_by(SupervisorGuidance.created_at.desc())
            .limit(20)
        )
    )
    operation_rows = list(
        await db.scalars(
            select(OrchestrationDecision)
            .where(
                OrchestrationDecision.org_id == flow.org_id,
                OrchestrationDecision.flow_id == flow.id,
                OrchestrationDecision.kind == "supervisor_tool",
                OrchestrationDecision.actor_kind == "service",
            )
            .order_by(OrchestrationDecision.created_at.desc(), OrchestrationDecision.id.desc())
            .limit(24)
        )
    )
    tool_activities = []
    for operation in operation_rows:
        value = json.loads(operation.reason)
        result = value.get("result", {})
        tool_activities.append(
            dict(
                id=operation.id,
                node_id=operation.node_id,
                operation=value["operation"],
                status=result.get("status"),
                detail=result.get("message") or result.get("detail"),
                created_at=operation.created_at,
            )
        )
    return dict(
        tool_activities=tool_activities,
        flow_id=flow.id,
        persona=PERSONA,
        enabled=enabled,
        revision=supervisor.revision if supervisor else 0,
        model_id=selected or DEFAULT_MODEL,
        readiness=prerequisites,
        status=schedule_state(
            enabled=enabled,
            paused=flow.execution_paused or bool(flow.archived_at),
            complete=complete,
            active=bool(supervisor and supervisor.active_check_id),
            blocked=bool(supervisor and supervisor.error) or bool(prerequisites and prerequisites["status"] == "blocked"),
            unavailable=bool(prerequisites and prerequisites["status"] == "unavailable"),
            next_check_at=upcoming,
            now=datetime.now(UTC),
        ),
        last_check_at=supervisor.last_check_at if supervisor else None,
        next_check_at=upcoming,
        summary=supervisor.summary if supervisor else None,
        error=prerequisites["message"] if not ready else supervisor.error if supervisor else None,
        contexts=[
            dict(node_id=row["node_id"], **row["branch_context"])
            for row in (checks[0].submit.get("inputs", {}).get("flow", {}).get("nodes", []) if checks else [])
            if row.get("branch_context", {}).get("url")
        ],
        checks=[
            dict(
                id=c.id,
                trigger=c.trigger,
                status=c.status,
                created_at=c.created_at,
                completed_at=c.completed_at,
                cost_usd=c.charged_usd if c.cost_settled else None,
                reserved_usd=0 if c.cost_settled else c.charged_usd,
            )
            for c in checks
        ],
        activities=[
            dict(
                id=a.id,
                node_id=a.node_id,
                run_id=a.run_id,
                status=a.status,
                reason=a.reason,
                instruction=a.instruction,
                outcome=a.outcome,
                created_at=a.created_at,
                delivered_at=a.delivered_at,
            )
            for a in activities
        ],
    )


@router.get("/flows/{flow_id}/supervisor")
async def get_supervisor(flow_id: str, current_user: User, db: DB):
    return await view(db, await flow_for(db, current_user, flow_id, permission=Permission.USAGE_READ))


@router.put("/flows/{flow_id}/supervisor")
async def set_supervisor(flow_id: str, body: Setting, current_user: User, db: DB):
    flow = await flow_for(db, current_user, flow_id, permission=Permission.PLAN_APPROVE, write=True)
    try:
        human = await authorize_human_session(current_user, db)
    except BootstrapRefusedError:
        raise HTTPException(403, "An authenticated human must change supervision.") from None
    if flow.archived_at:
        raise HTTPException(409, "Archived flows cannot change supervision.")
    supervisor = await db.scalar(
        select(FlowSupervisor).where(FlowSupervisor.flow_id == flow.id, FlowSupervisor.org_id == flow.org_id).with_for_update()
    )
    revision = supervisor.revision if supervisor else 0
    if revision != body.expected_revision:
        raise HTTPException(409, "Supervisor settings changed. Refresh before saving.")
    if supervisor is None:
        supervisor = FlowSupervisor(flow_id=flow.id, org_id=flow.org_id, owner_id=human.user_id, revision=0, enabled=False)
        db.add(supervisor)
    if body.enabled != supervisor.enabled:
        supervisor.enabled = body.enabled
        supervisor.revision += 1
        supervisor.owner_id = human.user_id
        supervisor.updated_at = datetime.now(UTC)
        supervisor.next_check_at = datetime.now(UTC) if body.enabled else None
        supervisor.last_trigger = None
        supervisor.error = None
        if not body.enabled:
            await db.execute(
                update(SupervisorGuidance)
                .where(
                    SupervisorGuidance.org_id == flow.org_id,
                    SupervisorGuidance.check_id.in_(
                        select(SupervisorCheck.id).where(
                            SupervisorCheck.org_id == flow.org_id,
                            SupervisorCheck.flow_id == flow.id,
                        )
                    ),
                    SupervisorGuidance.status.in_(["pending", "queued", "uncertain"]),
                )
                .values(status="superseded", outcome="Supervision disabled before guidance handoff.")
            )
        db.add(
            OrchestrationDecision(
                org_id=flow.org_id,
                flow_id=flow.id,
                kind="supervisor_enabled" if body.enabled else "supervisor_disabled",
                actor_id=human.user_id,
                actor_kind="human",
                actor_role="flow_controller",
                reason="Flow-wide observation and guidance within accepted scope and budget enabled"
                if body.enabled
                else "New supervisor checks and queued guidance disabled",
            )
        )
    await db.commit()
    return await view(db, flow)
