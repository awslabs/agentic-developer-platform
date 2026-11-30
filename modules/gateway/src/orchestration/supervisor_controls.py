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
from .supervisor_contract import Guidance, SupervisorReport, aware
from .supervisor_models import FlowSupervisor, SupervisorCheck, SupervisorGuidance


async def checking_task_authorizes_guidance(check, now):
    from src.tasks.routes import get_store

    task = await run_in_threadpool(get_store().repository.read_task, check.task_id)
    if (
        not task
        or task.get("scope") != {"tenant": check.org_id, "canonical_principal": "human:" + check.owner_id}
        or datetime.fromisoformat(task["deadline_at"].replace("Z", "+00:00")) <= now
    ):
        return False
    if task.get("state") in {"accepted", "queued", "running", "waiting_for_input"}:
        return True
    # The Task can finish before the scheduler projects its successful result
    # onto SupervisorCheck. Apply the same report validation as reconcile so
    # that this short window does not revoke already queued guidance. Failed,
    # cancelled and malformed results remain refusals; all flow fences below
    # still apply at the physical handoff.
    result = task.get("result")
    if task.get("state") != "completed" or not isinstance(result, dict) or result.get("process_exit_validated") is not True:
        return False
    try:
        report = SupervisorReport.model_validate(result.get("report"))
        for value in report.recommendations:
            Guidance.model_validate_json(value)
    except ValueError:
        return False
    return True


async def current_authority(db, command, *, now):
    from .supervisor import current_scope

    check = await db.get(SupervisorCheck, command.check_id)
    if check is None or check.org_id != command.org_id or check.status not in {"checking", "completed"}:
        raise BootstrapRefusedError("supervisor check unavailable")
    if check.status == "checking" and not await checking_task_authorizes_guidance(check, now):
        raise BootstrapRefusedError("Supervisor Task no longer authorizes guidance")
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
        or (check.status == "checking" and supervisor.active_check_id != check.id)
        or supervisor.revision != check.setting_revision
        or aware(command.expires_at) <= now
    ):
        raise BootstrapRefusedError("supervisor guidance is no longer current")
    original = next((row for row in check.submit.get("inputs", {}).get("flow", {}).get("nodes", []) if row.get("node_id") == command.node_id), None)
    if original is None or original.get("attempt") != node.attempts:
        raise BootstrapRefusedError("supervisor guidance belongs to an earlier story attempt")
    admission = await current_scope(db, flow, supervisor)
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
        await db.commit()
    return {"allowed": True, "command_id": body.command_id, "generation": generation, "max_round_trip_ms": 1000, "delivery_consumed": True}


RECONCILABLE_STATUSES = ("pending", "uncertain", "queued", "handoff_authorized")


async def reconcile_delivery(db, service, command):
    """Read the existing journal; never replay a queued/consumed instruction."""
    from src.activity.control_service import ControlError

    try:
        state = await service.state_for_agent(run_id=command.run_id, tenant_id=command.org_id, generation=command.generation)
    except ControlError as exc:
        state = None
        target_gone = exc.status_code in {404, 410}
    except Exception:
        state = None
        target_gone = False
    else:
        target_gone = state.state == "terminal" or state.generation != command.generation
    # A handoff may have consumed its authority while the journal was read.
    await db.refresh(command, with_for_update=True)
    if command.status not in RECONCILABLE_STATUSES:
        return
    receipt = next((r for r in state.commands if r.command_id == command.id and r.action == "steer"), None) if state and not target_gone else None
    if receipt and receipt.status in {"delivered", "applied"} and command.status == "handoff_authorized":
        command.status = "delivered"
        try:
            command.delivered_at = aware(datetime.fromisoformat(receipt.delivered_at.replace("Z", "+00:00")))
        except (AttributeError, TypeError, ValueError):
            command.delivered_at = datetime.now(UTC)
        command.outcome = "Worker confirmed guidance handoff; subsequent progress remains to be verified."
    elif receipt and receipt.status in {"rejected", "cancelled"}:
        command.status = receipt.status
        command.outcome = (receipt.reason or "Worker did not deliver the guidance.")[:512]
        command.delivered_at = None
    elif receipt and receipt.status == "unknown":
        command.status = "unknown"
        command.outcome = "Worker could not confirm delivery; this command will not be replayed."
    elif target_gone or aware(command.expires_at) <= datetime.now(UTC):
        consumed = command.status == "handoff_authorized"
        command.status = "unknown" if consumed else "superseded"
        command.outcome = (
            "Delivery authority was consumed, but physical handoff could not be confirmed."
            if consumed
            else "Target ended, changed generation, or guidance expired before delivery was authorized."
        )
        command.delivered_at = None
    elif receipt and receipt.status == "pending" and command.status == "uncertain":
        command.status = "queued"
        command.outcome = "Worker confirmed guidance is queued; awaiting physical handoff."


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
                .where(SupervisorGuidance.org_id == org_id, SupervisorCheck.flow_id == flow_id, SupervisorGuidance.status.in_(RECONCILABLE_STATUSES))
                .order_by(SupervisorGuidance.created_at, SupervisorGuidance.id)
                .limit(8)
            )
        )
        for command in commands:
            try:
                if command.status != "pending":
                    await reconcile_delivery(db, service, command)
                    await db.commit()
                    if command.status != "uncertain":
                        continue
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
                await db.refresh(command, with_for_update=True)
                if command.status not in RECONCILABLE_STATUSES:
                    continue
                if receipt.command_status in {"rejected", "cancelled", "unknown"}:
                    command.status = receipt.command_status
                    command.outcome = "Worker reported guidance " + receipt.command_status + "."
                elif receipt.command_status in {"delivered", "applied"} and command.status == "handoff_authorized":
                    command.status = "delivered"
                    command.delivered_at = datetime.now(UTC)
                    command.outcome = "Worker confirmed guidance handoff; subsequent progress remains to be verified."
                else:
                    if command.status != "handoff_authorized":
                        command.status = "queued"
                    command.outcome = "Guidance accepted; awaiting physical delivery and subsequent progress."
            except BootstrapRefusedError:
                command.status = "superseded"
                command.outcome = "Flow, plan, target, or supervisor setting changed."
            except Exception:
                await db.rollback()
                command = await db.get(SupervisorGuidance, command.id)
                if command.status in {"pending", "queued", "uncertain"}:
                    command.status = "uncertain"
                    command.outcome = "Delivery unconfirmed; reconcile the same command."
            await db.commit()
