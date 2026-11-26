"""Signed, revocable supervisor guidance; never human-session impersonation."""

import hmac
from datetime import UTC, datetime
from types import SimpleNamespace

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.envelope import sign_envelope
from src.agentauth.grants import AgentAction

from .models import OrchestrationFlow, OrchestrationNode
from .supervisor_contract import aware
from .supervisor_models import FlowSupervisor, SupervisorCheck, SupervisorGuidance


async def current_authority(db, command, *, now):
    from .supervisor import live_scope

    check = await db.get(SupervisorCheck, command.check_id)
    if check is None or check.org_id != command.org_id or check.status != "completed":
        raise BootstrapRefusedError("supervisor check unavailable")
    supervisor = await db.scalar(
        select(FlowSupervisor)
        .where(
            FlowSupervisor.flow_id == check.flow_id,
            FlowSupervisor.org_id == command.org_id,
        )
        .with_for_update()
    )
    flow = await db.scalar(
        select(OrchestrationFlow).where(
            OrchestrationFlow.id == check.flow_id,
            OrchestrationFlow.org_id == command.org_id,
        )
    )
    node = await db.scalar(
        select(OrchestrationNode).where(
            OrchestrationNode.id == command.node_id,
            OrchestrationNode.org_id == command.org_id,
            OrchestrationNode.flow_id == check.flow_id,
        )
    )
    if (
        not supervisor
        or not flow
        or not node
        or node.state not in {"running", "awaiting_merge"}
        or supervisor.revision != check.setting_revision
        or aware(command.expires_at) <= now
    ):
        raise BootstrapRefusedError("supervisor guidance is no longer current")
    original = next((row for row in check.submit.get("inputs", {}).get("flow", {}).get("nodes", []) if row.get("node_id") == command.node_id), None)
    if original is None or original.get("attempt") != node.attempts:
        raise BootstrapRefusedError("supervisor guidance belongs to an earlier story attempt")
    admission = await live_scope(db, flow, supervisor)
    if admission is None or admission.plan_version != check.plan_version:
        raise BootstrapRefusedError("supervisor guidance authority withdrawn")
    return check


async def deliver_supervisor_guidance(runtime, body, *, target, generation, raw):
    """Worker calls at physical input handoff; setting changes revoke queued work."""
    from src.shared.database import get_session_factory

    async with get_session_factory()() as db:
        command = await db.scalar(
            select(SupervisorGuidance)
            .where(
                SupervisorGuidance.id == body.command_id,
                SupervisorGuidance.org_id == target.tenant_id,
            )
            .with_for_update()
        )
        if (
            command is None
            or body.action is not AgentAction.STEER
            or command.run_id != target.invocation_id
            or command.generation != generation
            or command.status not in {"pending", "queued", "uncertain"}
            or not hmac.compare_digest(command.grant_ref, body.queued_grant_ref or "")
            or not hmac.compare_digest(command.request_body.encode(), raw)
        ):
            raise BootstrapRefusedError("supervisor guidance does not match this execution")
        check = await current_authority(db, command, now=datetime.now(UTC))
        execution = await run_in_threadpool(runtime.store.authority.load_execution, invocation_id=target.invocation_id, tenant_id=target.tenant_id)
        if execution is None or execution.flow_id != check.flow_id or execution.current_attempt != target.attempt:
            raise BootstrapRefusedError("supervisor target changed")
        command.status = "handoff_authorized"
        command.delivered_at = datetime.now(UTC)
        await db.commit()
    return {"allowed": True, "command_id": body.command_id, "generation": generation, "max_round_trip_ms": 1000, "delivery_consumed": True}


async def deliver_pending(factory, *, flow_id, org_id):
    from src.activity.control_service import ControlService
    from src.agentauth.routes import get_agent_runtime

    runtime = get_agent_runtime()
    service = ControlService(authority_store=runtime.store)
    async with factory() as db:
        commands = list(
            await db.scalars(
                select(SupervisorGuidance)
                .join(
                    SupervisorCheck,
                    SupervisorCheck.id == SupervisorGuidance.check_id,
                )
                .where(
                    SupervisorGuidance.org_id == org_id, SupervisorCheck.flow_id == flow_id, SupervisorGuidance.status.in_(["pending", "uncertain"])
                )
                .limit(8)
            )
        )
        for command in commands:
            try:
                check = await current_authority(db, command, now=datetime.now(UTC))
                envelope = sign_envelope(
                    tenant_id=org_id,
                    principal="system:flow-supervisor",
                    authority_kind="flow_supervisor",
                    flow_id=flow_id,
                    authority_reference_id=check.id,
                    target_run_id=command.run_id,
                    target_generation=command.generation,
                    action="steer",
                    command_id=command.id,
                    request_body=command.request_body.encode(),
                    queued_grant_ref=command.grant_ref,
                )
                prepared = SimpleNamespace(
                    envelope=envelope,
                    authorized=SimpleNamespace(
                        target=SimpleNamespace(run_id=command.run_id, generation=command.generation),
                        credential=SimpleNamespace(tenant_id=org_id),
                        action=AgentAction.STEER,
                    ),
                )
                # Do not hold SQL locks while the worker revalidates the command.
                await db.commit()
                receipt, _ = await service.command_for_agent(prepared, request_body=command.request_body.encode())
                await db.refresh(command)
                if receipt.command_status == "delivered":
                    command.status = "delivered"
                elif command.status != "handoff_authorized":
                    command.status = "queued"
                command.outcome = "Guidance accepted; awaiting physical delivery and subsequent progress."
            except BootstrapRefusedError:
                command.status = "superseded"
                command.outcome = "Flow, plan, target, or supervisor setting changed."
            except Exception:
                await db.rollback()
                command = await db.get(SupervisorGuidance, command.id)
                if command.status not in {"delivered", "handoff_authorized"}:
                    command.status = "uncertain"
                    command.outcome = "Delivery unconfirmed; reconcile the same command."
            await db.commit()
