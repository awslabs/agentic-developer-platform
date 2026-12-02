"""Optional supervision through Task admission; delivery remains engine-owned.

The flow row serializes settings, scheduling and admission. A frozen request is
committed before Task admission, so lost acknowledgements replay one Task. One
active check per flow also survives disabling/re-enabling and engine restarts.
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import exists, or_, select
from starlette.concurrency import run_in_threadpool

from .models import OrchestrationAcceptedPlan, OrchestrationExecution, OrchestrationFlow, OrchestrationNode, OrchestrationWorkClaim
from .supervisor_contract import INSTRUCTIONS, INTERVAL_SECONDS, MAX_CHECK_USD, PERSONA, Guidance, SupervisorReport, aware, guidance_text
from .supervisor_models import FlowSupervisor, SupervisorCheck, SupervisorGuidance

logger = logging.getLogger(__name__)
LIMITS = {"max_duration_minutes": 5, "max_turns": 8, "max_output_tokens_per_turn": 4096, "max_usd_per_task": MAX_CHECK_USD}


async def current_scope(db, flow, supervisor):
    """Current authority for an already accepted check and its queued guidance."""
    from src.agentauth.human_control import require_live_human_membership

    from .policy_admission import load_in_force_policy

    if not supervisor.enabled or flow.archived_at or flow.execution_paused:
        return None
    if os.environ.get("FEATURE_ORCHESTRATION_ENGINE_ENABLED", "false").lower() != "true":
        return None
    await require_live_human_membership(db, user_id=supervisor.owner_id, tenant_id=flow.org_id)
    admission = await load_in_force_policy(db, org_id=flow.org_id, flow_id=flow.id)
    if admission.refusal or admission.policy is None or aware(admission.policy.expires_at) <= datetime.now(UTC):
        return None
    return admission


async def live_scope(db, flow, supervisor):
    """New checks also need open intake; existing checks retain current authority."""
    if os.environ.get("ADP_TASK_API_ADMISSION_ENABLED", "false").lower() != "true":
        return None
    return await current_scope(db, flow, supervisor)


async def evidence(db, flow):
    """Bounded, tenant-scoped evidence. Unreadable activity never implies liveness."""
    from .node_activity import load_bounded_story_execution

    nodes = list(
        await db.scalars(
            select(OrchestrationNode)
            .where(
                OrchestrationNode.org_id == flow.org_id,
                OrchestrationNode.flow_id == flow.id,
                OrchestrationNode.state != "superseded",
            )
            .order_by(OrchestrationNode.id)
            .limit(101)
        )
    )
    if len(nodes) > 100:
        raise ValueError("Supervisor evidence exceeds the 100-node bound")
    rows = []
    for node in nodes:
        execution = await db.scalar(
            select(OrchestrationExecution).where(
                OrchestrationExecution.org_id == flow.org_id,
                OrchestrationExecution.node_id == node.id,
                OrchestrationExecution.cycle == node.attempts,
            )
        )
        row = dict(
            node_id=node.id,
            title=node.title,
            state=node.state,
            attempt=node.attempts,
            issue=node.issue_ref,
            repository=node.repository_identity,
            run_id=None,
        )
        if execution:
            row.update(
                phase=execution.phase,
                progress=execution.progress_note,
                block_code=execution.block_code,
                blocker=execution.block_required_input,
                progressed_at=str(execution.progressed_at),
            )
            claim = await db.scalar(
                select(OrchestrationWorkClaim).where(
                    OrchestrationWorkClaim.org_id == flow.org_id,
                    OrchestrationWorkClaim.id == execution.claim_id,
                    OrchestrationWorkClaim.generation == execution.claim_generation,
                )
            )
            if claim and claim.active_run_id and node.state in {"running", "awaiting_merge"}:
                try:
                    activities = await load_bounded_story_execution(org_id=flow.org_id, run_ids=[claim.active_run_id], deadline=time.monotonic() + 5)
                    activity = activities.get(claim.active_run_id)
                    if activity and activity.activity:
                        row.update(run_id=activity.activity.invocation_id, activity=activity.activity.model_dump(mode="json"))
                except Exception:
                    row["activity_unavailable"] = True
        rows.append(row)
    plan = await db.scalar(
        select(OrchestrationAcceptedPlan).where(
            OrchestrationAcceptedPlan.org_id == flow.org_id,
            OrchestrationAcceptedPlan.flow_id == flow.id,
            OrchestrationAcceptedPlan.superseded_at.is_(None),
        )
    )
    recent = list(
        await db.scalars(
            select(SupervisorCheck)
            .where(
                SupervisorCheck.org_id == flow.org_id,
                SupervisorCheck.flow_id == flow.id,
                SupervisorCheck.completed_at.is_not(None),
            )
            .order_by(SupervisorCheck.created_at.desc())
            .limit(3)
        )
    )
    value = dict(
        flow_id=flow.id,
        goal=flow.title,
        description=flow.description,
        product_id=flow.product_id,
        nodes=rows,
        accepted_plan=plan.plan_document if plan else None,
        previous_checks=[c.report for c in recent if c.report],
    )
    from src.products.models import Product

    from .models import OrchestrationPullRequestBinding
    from .supervisor_context import read_context

    if flow.product_id:
        product = await db.scalar(select(Product).where(Product.tenant_id == flow.org_id, Product.id == flow.product_id))
        if product:
            value["product_profile"] = dict(goals=product.goals, configuration=product.profile_configuration)
    bindings = list(
        await db.scalars(
            select(OrchestrationPullRequestBinding)
            .where(
                OrchestrationPullRequestBinding.org_id == flow.org_id,
                OrchestrationPullRequestBinding.flow_id == flow.id,
                OrchestrationPullRequestBinding.state == "active",
            )
            .limit(100)
        )
    )
    by_node = {row["node_id"]: row for row in rows}
    guidance = list(
        await db.scalars(
            select(SupervisorGuidance)
            .join(SupervisorCheck)
            .where(
                SupervisorGuidance.org_id == flow.org_id,
                SupervisorCheck.org_id == flow.org_id,
                SupervisorCheck.flow_id == flow.id,
            )
            .order_by(SupervisorGuidance.created_at.desc())
            .limit(20)
        )
    )
    for item in guidance:
        current = by_node.get(item.node_id)
        if not current or item.status != "delivered":
            continue
        if current["state"] in {"passed", "waived"}:
            item.status = "progress_observed"
            item.outcome = "Engine confirmed this node's completion after guidance."
    value["previous_guidance"] = [
        dict(node_id=g.node_id, run_id=g.run_id, instruction=g.instruction, status=g.status, outcome=g.outcome, sent_at=str(g.delivered_at))
        for g in guidance
    ]
    for binding in bindings:
        row = by_node.get(binding.node_id)
        if row is None or row["attempt"] != binding.attempt:
            continue
        try:
            row["branch_context"] = await read_context(binding)
        except Exception:
            row["branch_context"] = {"status": "unavailable"}
    if len(json.dumps(value, default=str).encode()) > 48000:
        raise ValueError("Supervisor evidence exceeds the bounded Task input; no partial assessment was submitted")
    return value


async def bounded_evidence(db, flow):
    # A slow repository must not monopolize the scheduler across other flows.
    async with asyncio.timeout(30):
        return await evidence(db, flow)


def event_key(snapshot):
    stalled = [
        (r["node_id"], r["attempt"], r.get("block_code"), r["state"])
        for r in snapshot["nodes"]
        if r.get("block_code") or r["state"] in {"failed", "halted"}
    ]
    return hashlib.sha256(json.dumps(sorted(stalled), sort_keys=True).encode()).hexdigest() if stalled else None


async def reserve_check(db, flow, admission, check):
    from .flow_budget import flow_reservation_target, get_flow_reservations
    from .policy_admission import _observed_spend

    nodes = list(
        await db.scalars(
            select(OrchestrationNode).where(
                OrchestrationNode.org_id == flow.org_id,
                OrchestrationNode.flow_id == flow.id,
            )
        )
    )
    spend = await _observed_spend(db, org_id=flow.org_id, flow_slug=flow.slug, nodes=nodes, policy=admission.policy)
    if spend.total_usd is None:
        raise ValueError("Flow spend is not reconciled; supervisor check deferred")
    store = get_flow_reservations()
    target = flow_reservation_target(org_id=flow.org_id, flow_id=flow.id, policy=admission.policy, settled_usd=spend.total_usd)
    receipt = await store.reserve("supervisor:" + check.id, Decimal(check.charged_usd), [target])
    if not receipt or not receipt.admitted:
        raise ValueError("No flow budget headroom for a supervisor check")
    # Retain this bounded charge in the shared ledger for the flow lifetime.
    # Unknown Task cost never releases budget or becomes zero.


async def prepare(db, flow, supervisor, *, now):
    if supervisor.active_check_id:
        return await db.get(SupervisorCheck, supervisor.active_check_id)
    setting_revision = supervisor.revision
    admission = await live_scope(db, flow, supervisor)
    if admission is None:
        return None
    states = list(
        await db.execute(
            select(OrchestrationNode.id, OrchestrationNode.state, OrchestrationNode.attempts).where(
                OrchestrationNode.flow_id == flow.id, OrchestrationNode.org_id == flow.org_id, OrchestrationNode.state != "superseded"
            )
        )
    )
    if not states or all(row.state in {"passed", "waived"} for row in states):
        supervisor.next_check_at = None
        return None
    blocked = dict(
        (
            await db.execute(
                select(OrchestrationExecution.node_id, OrchestrationExecution.block_code)
                .join(
                    OrchestrationNode,
                    OrchestrationNode.id == OrchestrationExecution.node_id,
                )
                .where(
                    OrchestrationExecution.cycle == OrchestrationNode.attempts,
                    OrchestrationExecution.org_id == flow.org_id,
                    OrchestrationExecution.flow_id == flow.id,
                    OrchestrationExecution.status == "blocked",
                )
            )
        ).all()
    )
    incident = event_key({"nodes": [dict(node_id=r.id, state=r.state, attempt=r.attempts, block_code=blocked.get(r.id)) for r in states]})
    early = incident is not None and incident != supervisor.last_trigger
    if not early and supervisor.next_check_at and aware(supervisor.next_check_at) > now:
        return None
    snapshot = await bounded_evidence(db, flow)
    if incident is None and not any(row.get("run_id") for row in snapshot["nodes"]):
        # Agent startup and normal queues need observation, not paid advice.
        # Recheck soon so the first guidance can reach a newly active worker.
        supervisor.next_check_at = now + timedelta(seconds=30)
        return None
    from src.agentauth.task_admission_routes import get_admission

    enrollment = await run_in_threadpool(get_admission().policies.get, tenant_id=flow.org_id, canonical_principal_id="human:" + supervisor.owner_id)
    if not enrollment or enrollment.get("status") != "active" or PERSONA not in enrollment.get("allowed_personas", []):
        supervisor.error = "Enable Delivery Flow Supervisor in the owner's Task API enrollment before checks can run."
        supervisor.next_check_at = now + timedelta(seconds=INTERVAL_SECONDS)
        return None
    await db.refresh(supervisor, with_for_update=True)
    await db.refresh(flow)
    if not supervisor.enabled or supervisor.revision != setting_revision or supervisor.active_check_id or flow.execution_paused or flow.archived_at:
        return None
    check_id = str(uuid.uuid4())
    check = SupervisorCheck(
        id=check_id,
        org_id=flow.org_id,
        flow_id=flow.id,
        owner_id=supervisor.owner_id,
        setting_revision=supervisor.revision,
        plan_version=admission.plan_version,
        trigger="stall" if early else "scheduled",
        # Freeze the allowance before reserving or submitting. Existing checks
        # keep their original ceiling across a release or enrollment change.
        charged_usd=min(Decimal(MAX_CHECK_USD), Decimal(str(enrollment.get("limits", {}).get("max_usd_per_task", MAX_CHECK_USD)))),
        submit=dict(
            schema_version="1.0",
            persona=PERSONA,
            instructions=INSTRUCTIONS,
            inputs={"flow": snapshot, "supervisor_check_id": check_id},
            external_reference="flow-supervisor:" + flow.id,
            **({"product_id": flow.product_id} if flow.product_id else {}),
            **({"project_id": flow.project_id} if flow.project_id else {}),
        ),
    )
    db.add(check)
    supervisor.active_check_id = check_id
    supervisor.last_trigger = incident
    supervisor.error = None
    await db.commit()
    return check


async def reconcile(db, flow, supervisor, check, *, now):
    from src.agentauth.model_policy import ModelPolicyError
    from src.agentauth.task_admission import TaskAdmissionError
    from src.agentauth.task_admission_routes import get_admission
    from src.tasks.authz import Caller
    from src.tasks.routes import get_store

    await db.refresh(supervisor, with_for_update=True)
    await db.refresh(check, with_for_update=True)
    if check.completed_at is not None:
        return

    if not check.task_id:
        await db.refresh(supervisor, with_for_update=True)
        await db.refresh(flow)
        admission = await live_scope(db, flow, supervisor)
        if admission is None or supervisor.revision != check.setting_revision or admission.plan_version != check.plan_version:
            # No task can have been submitted unless status says admission_pending.
            if check.status == "prepared":
                check.status = "cancelled"
                check.completed_at = now
                supervisor.active_check_id = None
                return
            # Read a lost receipt without creating a Task after withdrawal.
            from src.tasks.records import idempotency_partition

            key = idempotency_partition(tenant=flow.org_id, canonical_principal="human:" + check.owner_id, idempotency_key="supervisor-" + check.id)
            existing = await run_in_threadpool(get_admission().repository._read_idempotency, key)
            if not existing:
                check.status = "cancelled"
                check.completed_at = now
                supervisor.active_check_id = None
                return
            check.task_id = existing["task_id"]
        if check.status == "prepared":
            # The frozen check already exists before this external reservation.
            # A crash reuses its ID instead of leaking an untracked budget hold.
            await reserve_check(db, flow, admission, check)
            check.status = "admission_pending"
            await db.commit()
            await db.refresh(supervisor, with_for_update=True)
            await db.refresh(flow)
            if not supervisor.enabled or supervisor.revision != check.setting_revision or flow.execution_paused or flow.archived_at:
                return
        caller = Caller(principal_id="human:" + check.owner_id, tenant_id=flow.org_id, scopes=frozenset({"adp-tasks/submit"}))
        if not check.task_id:
            try:
                receipt = await get_admission().admit(
                    caller=caller,
                    submit=check.submit,
                    idempotency_key="supervisor-" + check.id,
                    db=db,
                    limit_overrides={**LIMITS, "max_usd_per_task": float(check.charged_usd)},
                )
            except (TaskAdmissionError, ModelPolicyError) as exc:
                if isinstance(exc, TaskAdmissionError) and (exc.status >= 500 or exc.status == 429):
                    raise
                # A definite refusal must not strand the flow in checking. A
                # consistent receipt read first resolves a possible earlier ACK loss.
                from src.tasks.records import idempotency_partition

                key = idempotency_partition(
                    tenant=flow.org_id, canonical_principal="human:" + check.owner_id, idempotency_key="supervisor-" + check.id
                )
                receipt = await run_in_threadpool(get_admission().repository._read_idempotency, key)
                if not receipt:
                    if isinstance(exc, ModelPolicyError):
                        # Keep this check, its reservation and idempotency key.
                        # Renewal can unblock it without a new paid check.
                        supervisor.error = (
                            "Model verification is missing or expired. This check will retry automatically after verification succeeds. "
                            "Ordinary delivery continues."
                            if exc.reason == "task_model_probe_required"
                            else "Supervisor model unavailable: " + exc.reason
                        )[:512]
                        return
                    check.status, check.completed_at = "cancelled", now
                    supervisor.active_check_id = None
                    supervisor.next_check_at = now + timedelta(seconds=INTERVAL_SECONDS) if supervisor.enabled else None
                    supervisor.error = "Supervisor admission refused: " + exc.code
                    return
            check.task_id = receipt["task_id"]
        check.status = "checking"
        supervisor.error = None
        await db.commit()
    record = await run_in_threadpool(get_store().load_task, task_id=check.task_id)
    if record is None or record.tenant_id != flow.org_id or record.owner_principal_id != "human:" + check.owner_id:
        raise ValueError("Supervisor Task readback is unavailable")
    supervisor.error = None
    if not record.is_terminal:
        if not supervisor.enabled and record.runtime_attempt_id is None:
            from src.tasks.task_commands import TaskCommands

            commands = TaskCommands(get_store().repository)
            await run_in_threadpool(
                commands.admit,
                task_id=check.task_id,
                command_id=str(uuid.UUID(hashlib.sha256(("supervisor-cancel:" + check.id).encode()).hexdigest()[:32], version=4)),
                kind="cancel",
                payload={"reason": "Flow supervision disabled"},
                principal="human:" + check.owner_id,
                tenant=flow.org_id,
                expires_at=now + timedelta(minutes=1),
            )
            await run_in_threadpool(commands.cancel_unstarted, check.task_id)
        return
    result = record.result or {}
    check.completed_at = now
    check.status = record.status
    supervisor.active_check_id = None
    supervisor.last_check_at = now
    supervisor.next_check_at = now + timedelta(seconds=INTERVAL_SECONDS) if supervisor.enabled else None
    if result.get("process_exit_validated") is not True or record.status != "completed":
        supervisor.error = "Supervisor check did not complete; ordinary delivery continues."
        return
    try:
        report = SupervisorReport.model_validate(result.get("report"))
        recommendations = [Guidance.model_validate_json(value) for value in report.recommendations]
    except ValueError:
        check.status = "invalid_report"
        supervisor.error = "Supervisor returned invalid guidance; no instructions were sent."
        return
    check.report = report.model_dump()
    supervisor.summary = report.summary
    # Keep the final check and last check-in durable even if a later evidence
    # refresh or guidance transport fails. Do not hold its lock during Git I/O.
    await db.commit()
    await db.refresh(supervisor)
    if check.submit.get("inputs", {}).get("supervisor_check_id"):
        return
    admission = await live_scope(db, flow, supervisor)
    if admission is None or supervisor.revision != check.setting_revision or admission.plan_version != check.plan_version:
        return
    current = await bounded_evidence(db, flow)
    targets = {(r["node_id"], r["run_id"]) for r in current["nodes"] if r["run_id"]}
    from src.agentauth.routes import get_agent_runtime

    runtime = get_agent_runtime()
    seen = set()
    for row in current["nodes"]:
        if not row["run_id"] or any(g.run_id == row["run_id"] for g in recommendations):
            continue
        prior = await db.scalar(
            select(SupervisorGuidance.id)
            .where(
                SupervisorGuidance.org_id == flow.org_id,
                SupervisorGuidance.run_id == row["run_id"],
            )
            .limit(1)
        )
        if prior is None and len(recommendations) < 8:
            recommendations.append(
                Guidance(
                    node_id=row["node_id"],
                    run_id=row["run_id"],
                    reason="Flow supervision enabled; establish a checkpoint on the existing issue branch.",
                    instruction=(
                        "Continue the accepted work. Keep a brief supervisor checkpoint at normal commit boundaries, "
                        "recording progress, blockers and next steps."
                    ),
                    context=report.summary[:180],
                )
            )
    for guidance in recommendations:
        if (guidance.node_id, guidance.run_id) not in targets or guidance.run_id in seen:
            continue
        seen.add(guidance.run_id)
        target = await run_in_threadpool(runtime.store.authority.load_execution, invocation_id=guidance.run_id, tenant_id=flow.org_id)
        if not target or target.flow_id != flow.id:
            continue
        registration = await run_in_threadpool(runtime.store._read, f"TENANT#{flow.org_id}", f"REG#{guidance.run_id}#{target.current_attempt}")
        if not registration:
            continue
        command_id = str(uuid.uuid4())
        text = guidance_text(guidance, flow_id=flow.id, check_id=check.id)
        db.add(
            SupervisorGuidance(
                id=command_id,
                org_id=flow.org_id,
                check_id=check.id,
                node_id=guidance.node_id,
                run_id=guidance.run_id,
                generation=int(registration["generation"]["N"]),
                reason=guidance.reason,
                instruction=guidance.instruction,
                context=guidance.context,
                request_body=json.dumps({"command_id": command_id, "instruction": text}, separators=(",", ":")),
                grant_ref=secrets.token_hex(32),
                expires_at=now + timedelta(minutes=10),
            )
        )


async def run_supervisor_pass(factory):
    """Bounded independent pass. Supervision failure cannot roll back delivery."""
    from .supervisor_controls import RECONCILABLE_STATUSES, deliver_pending

    if os.environ.get("FEATURE_ORCHESTRATION_ENGINE_ENABLED", "false").lower() != "true":
        return

    async with factory() as db:
        ids = list(
            await db.scalars(
                select(FlowSupervisor.flow_id)
                .join(OrchestrationFlow, OrchestrationFlow.id == FlowSupervisor.flow_id)
                .where(
                    or_(
                        FlowSupervisor.active_check_id.is_not(None),
                        exists(
                            select(SupervisorGuidance.id)
                            .join(SupervisorCheck, SupervisorCheck.id == SupervisorGuidance.check_id)
                            .where(
                                SupervisorCheck.flow_id == FlowSupervisor.flow_id,
                                SupervisorGuidance.org_id == FlowSupervisor.org_id,
                                SupervisorGuidance.status.in_(RECONCILABLE_STATUSES),
                            )
                        ),
                        exists(
                            select(SupervisorCheck.id).where(
                                SupervisorCheck.flow_id == FlowSupervisor.flow_id,
                                SupervisorCheck.completed_at.is_not(None),
                                SupervisorCheck.reservation_released.is_(False),
                            )
                        ),
                        (
                            FlowSupervisor.enabled.is_(True)
                            & or_(FlowSupervisor.next_check_at.is_(None), FlowSupervisor.next_check_at <= datetime.now(UTC))
                            & exists(
                                select(OrchestrationNode.id).where(
                                    OrchestrationNode.flow_id == FlowSupervisor.flow_id,
                                    OrchestrationNode.state.not_in(["passed", "waived", "superseded"]),
                                )
                            )
                            & OrchestrationFlow.execution_paused.is_(False)
                            & OrchestrationFlow.archived_at.is_(None)
                        ),
                    ),
                )
                .order_by(FlowSupervisor.last_serviced_at.asc().nullsfirst(), FlowSupervisor.flow_id)
                .limit(10)
            )
        )
    for flow_id in ids:
        async with factory() as db:
            supervisor = await db.scalar(select(FlowSupervisor).where(FlowSupervisor.flow_id == flow_id))
            if supervisor is None:
                continue
            flow = await db.scalar(
                select(OrchestrationFlow).where(
                    OrchestrationFlow.id == flow_id,
                    OrchestrationFlow.org_id == supervisor.org_id,
                )
            )
            if flow is None:
                continue
            supervisor.last_serviced_at = datetime.now(UTC)
            await db.commit()
            try:
                from .supervisor_budget import settle_checks

                await settle_checks(db, flow)
                check = await prepare(db, flow, supervisor, now=datetime.now(UTC))
                if check:
                    await reconcile(db, flow, supervisor, check, now=datetime.now(UTC))
                await db.commit()
                await deliver_pending(factory, flow_id=flow_id, org_id=supervisor.org_id)
            except Exception as exc:
                await db.rollback()
                logger.exception("Flow supervisor check failed for %s", flow_id)
                supervisor = await db.get(FlowSupervisor, flow_id)
                supervisor.error = str(getattr(exc, "code", "Supervisor check unavailable; ordinary delivery continues."))[:512]
                await db.commit()
