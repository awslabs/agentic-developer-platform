"""Run-bound supervisor investigation, advisory steering and engine recovery.

The model cannot select a tenant/flow or supply owner authority. Every operation
is tied to the active engine-created check. Recovery only asks existing engine
machinery to act; it never clears a gate, replaces a claim or changes allowances.
"""

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from starlette.concurrency import run_in_threadpool

from src.agentauth.routes import require_agent_transport
from src.agentauth.task_agent_runtime import get_task_agent_runtime
from src.agentauth.task_runtime_routes import TaskAttemptBody, authenticate_task_attempt, require_body_attempt, task_runtime
from src.agentauth.task_service_policy import TaskServicePolicyStore
from src.agentauth.task_tool_routes import authorize_tool
from src.shared.database import get_db

from .models import OrchestrationDecision, OrchestrationExecution, OrchestrationNode, OrchestrationPullRequestBinding
from .supervisor_contract import Guidance, aware, guidance_text
from .supervisor_models import SupervisorGuidance
from .supervisor_tool_scope import scope_for

router = APIRouter(prefix="/internal/v1/agent/task", dependencies=[Depends(require_agent_transport)])
KIND = "supervisor_tool"
MAX_OPERATIONS = 24


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["flow", "node", "activity", "pull_request", "checkpoint", "release_task", "release_tasks"] | None = None
    node_id: str | None = Field(default=None, min_length=36, max_length=36)
    release_task_id: str | None = Field(default=None, pattern=r"^tsk_[0-9a-f-]{36}$")
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_attempt: int | None = Field(default=None, ge=1)
    preview_id: str | None = Field(default=None, min_length=36, max_length=36)
    reason: str | None = Field(default=None, min_length=1, max_length=180)
    instruction: str | None = Field(default=None, min_length=1, max_length=300)
    context: str | None = Field(default=None, min_length=1, max_length=180)


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    attempt: TaskAttemptBody
    operation_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    operation: Literal["inspect", "steer", "preview", "recover"]
    payload: Payload

    @model_validator(mode="after")
    def exact_arguments(self):
        supplied = set(self.payload.model_dump(exclude_none=True))
        required = {
            "inspect": {"kind"},
            "preview": {"node_id"},
            "steer": {"node_id", "run_id", "expected_attempt", "reason", "instruction", "context"},
            "recover": {"node_id", "preview_id", "reason"},
        }[self.operation]
        allowed = required | (
            {"node_id", "release_task_id"} if self.operation == "inspect" else {"release_task_id"} if self.operation == "steer" else set()
        )
        if not required <= supplied or supplied - allowed:
            raise ValueError("Arguments do not match the supervisor operation")
        if self.operation == "inspect" and (self.payload.kind == "flow") == bool(self.payload.node_id):
            raise ValueError("Only node inspections take a node identifier")
        if self.operation == "inspect" and (self.payload.kind == "release_task") != bool(self.payload.release_task_id):
            raise ValueError("Release Task inspection requires a Task identifier")
        return self


def limited(value, *, depth=0):
    """Explicitly bounded model view; full durable operation remains server-side."""
    if depth > 8:
        return "[nested evidence omitted]"
    if isinstance(value, str):
        return value if len(value) <= 1800 else value[:1800] + " [truncated]"
    if isinstance(value, list):
        return [limited(v, depth=depth + 1) for v in value[:20]] + ([{"more_items": len(value) - 20}] if len(value) > 20 else [])
    if isinstance(value, dict):
        return {k: limited(v, depth=depth + 1) for k, v in value.items()}
    return value


async def node_execution(db, flow, node_id):
    node = await db.scalar(
        select(OrchestrationNode).where(
            OrchestrationNode.id == node_id,
            OrchestrationNode.org_id == flow.org_id,
            OrchestrationNode.flow_id == flow.id,
        )
    )
    if node is None or node.state == "superseded":
        raise HTTPException(404, "Node is not in this flow")
    execution = await db.scalar(
        select(OrchestrationExecution).where(
            OrchestrationExecution.org_id == flow.org_id,
            OrchestrationExecution.node_id == node.id,
            OrchestrationExecution.flow_id == flow.id,
            OrchestrationExecution.cycle == node.attempts,
        )
    )
    return node, execution


def fence(node, execution, check):
    return dict(
        node_id=node.id,
        attempt=node.attempts,
        state=node.state,
        plan_version=check.plan_version,
        setting_revision=check.setting_revision,
        execution_id=execution.id if execution else None,
        execution_revision=execution.revision if execution else None,
        claim_id=execution.claim_id if execution else None,
        claim_generation=execution.claim_generation if execution else None,
    )


async def binding_for(db, node):
    return await db.scalar(
        select(OrchestrationPullRequestBinding).where(
            OrchestrationPullRequestBinding.org_id == node.org_id,
            OrchestrationPullRequestBinding.flow_id == node.flow_id,
            OrchestrationPullRequestBinding.node_id == node.id,
            OrchestrationPullRequestBinding.attempt == node.attempts,
            OrchestrationPullRequestBinding.state == "active",
        )
    )


async def inspect_release_task(flow, check, node, task_id):
    from src.tasks.records import task_ops_partition
    from src.tasks.store import _protected_grant_digest

    repository = task_runtime(get_task_agent_runtime()).repository
    task = await run_in_threadpool(repository.read_task, task_id)
    if task is None or task.get("scope") != {"tenant": flow.org_id, "canonical_principal": "human:" + check.owner_id}:
        raise HTTPException(403, "Release Task is not owned by this supervisor")
    grant = await run_in_threadpool(
        repository._get_authority, "TENANT#" + flow.org_id, f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}"
    )
    binding = {
        "flow_id": flow.id,
        "node_id": node.id,
        "attempt": node.attempts,
        "setting_revision": check.setting_revision,
        "plan_version": check.plan_version,
    }
    if (
        task.get("persona") != "agent-task-gpt-developer"
        or task.get("state") not in {"accepted", "queued", "running", "waiting_for_input"}
        or not grant
        or _protected_grant_digest(grant) != task.get("grant_digest")
        or task.get("input_payload", {}).get("inputs", {}).get("release_supervision") != {"flow_id": flow.id, "node_id": node.id}
        or grant.get("input", {}).get("release_supervision") != binding
        or (flow.product_id, flow.project_id)
        != (grant.get("input", {}).get("work_scope", {}).get("product_id"), grant.get("input", {}).get("work_scope", {}).get("project_id"))
    ):
        raise HTTPException(403, "Release Task supervision binding changed")
    release = grant.get("input", {}).get("release_settings", {})
    sources = [
        source["record_revision"]
        for source in release.get("configuration", {}).get("sources", [])
        if source.get("record_type") == "repository_commit"
        and source.get("record_id") == grant.get("repository_binding", {}).get("binding", {}).get("repository_id")
    ]
    if len(sources) != 1:
        raise HTTPException(403, "Release Task source binding unavailable")
    failure = await run_in_threadpool(repository._get, task_ops_partition(task_id), "RELEASE#FAILURE#" + sources[0])
    current = await run_in_threadpool(repository.read_task, task_id)
    if (
        current is None
        or current.get("state") not in {"accepted", "queued", "running", "waiting_for_input"}
        or any(current.get(key) != task[key] for key in ("scope", "invocation_id", "generation", "grant_digest"))
    ):
        raise HTTPException(403, "Release Task authority changed during inspection")
    expected = {"task_id": task_id, "invocation_id": task["invocation_id"], "grant_digest": task["grant_digest"], "source_revision": sources[0]}
    if failure is None:
        return {"status": "unavailable", "reason": "No retained provider failure diagnostics"}
    if failure.get("binding") != expected or not isinstance(failure.get("diagnostics"), dict):
        raise HTTPException(403, "Release Task failure evidence is not bound")
    return {
        "status": "observed",
        "task_id": task_id,
        "source_revision": sources[0],
        "repair_allowed": release["configuration"].get("allow_repair") is True and release["configuration"].get("max_repair_attempts", 0) >= 1,
        "diagnostics": limited(failure["diagnostics"]),
    }


async def discover_release_tasks(flow, check, node):
    from src.tasks.dynamo_read_store import DynamoTaskReadStore

    repository = task_runtime(get_task_agent_runtime()).repository
    ids, cursor = await run_in_threadpool(
        DynamoTaskReadStore(repository, s3_client=None, artifact_bucket="").list_owned,
        tenant=flow.org_id,
        principal="human:" + check.owner_id,
        limit=20,
        after=None,
    )
    matches = []
    for task_id in ids:
        try:
            observation = await inspect_release_task(flow, check, node, task_id)
        except HTTPException as error:
            if error.status_code != 403:
                raise
            continue
        matches.append({"task_id": task_id, "status": observation["status"]})
    return {"status": "observed", "tasks": matches, "truncated": cursor is not None}


async def inspect(db, flow, check, payload):
    from .supervisor import bounded_evidence

    kind = payload.kind
    if kind == "flow":
        snapshot = await bounded_evidence(db, flow)
        return dict(
            status="observed",
            flow_id=flow.id,
            goal=flow.title,
            product_profile=snapshot.get("product_profile"),
            nodes=[
                {k: r.get(k) for k in ("node_id", "title", "state", "attempt", "phase", "run_id", "block_code", "progress")}
                for r in snapshot["nodes"]
            ],
            previous_guidance=snapshot.get("previous_guidance", []),
        )
    node, execution = await node_execution(db, flow, payload.node_id)
    if kind == "release_tasks":
        return await discover_release_tasks(flow, check, node)
    if kind == "release_task":
        return await inspect_release_task(flow, check, node, payload.release_task_id)
    if kind == "node":
        from .accepted_node import accepted_node_contract, unresolved_required_inputs

        contract = await accepted_node_contract(db, node)
        return dict(
            status="observed",
            fence=fence(node, execution, check),
            contract=contract.node.model_dump(mode="json") if contract else None,
            missing_inputs=[p.model_dump(mode="json") for p in await unresolved_required_inputs(db, node)],
            phase=execution.phase if execution else None,
            progress=execution.progress_note if execution else None,
            block=execution.block_code if execution else None,
            required_input=execution.block_required_input if execution else None,
            next_check_at=execution.next_check_at if execution else None,
        )
    if kind == "activity":
        from .supervisor_activity import read_worker_explanations

        snapshot = await bounded_evidence(db, flow)
        row = next(row for row in snapshot["nodes"] if row["node_id"] == node.id)
        return dict(
            status="observed",
            node=row,
            worker_explanations=await read_worker_explanations(flow, row.get("run_id")),
            guidance=[r for r in snapshot.get("previous_guidance", []) if r["node_id"] == node.id],
        )
    binding = await binding_for(db, node)
    if binding is None:
        return dict(status="unavailable", reason="No current provider-verified PR binding")
    if kind == "checkpoint":
        from .supervisor_context import read_context

        return dict(status="observed", node_id=node.id, checkpoint=await read_context(binding))
    if kind == "pull_request":
        from .supervisor_ci import bounded_ci, github_failures, gitlab_failures

        if binding.provider == "gitlab":
            from .gitlab_provider import GitlabFlowClient

            api = await GitlabFlowClient.for_binding(binding)
            change = await api.merge_request(binding.pr_number)
            return dict(
                status="observed",
                provider="gitlab",
                ci=await bounded_ci(gitlab_failures(api, binding, change)),
                change={
                    k: change.get(k) for k in ("web_url", "state", "sha", "source_branch", "merge_status", "detailed_merge_status", "head_pipeline")
                },
            )
        from .repository_evaluation_provider import RepositoryEvidenceProvider

        api = RepositoryEvidenceProvider()
        change = (await api.request(binding, "GET", f"/repos/{binding.repo}/pulls/{binding.pr_number}")).json()
        if any(change[side]["repo"]["id"] != binding.provider_repository_id for side in ("base", "head")):
            raise HTTPException(409, "PR repository identity changed")
        head = change["head"]["sha"]
        checks = (await api.request(binding, "GET", f"/repos/{binding.repo}/commits/{head}/check-runs", params={"per_page": 100})).json()
        return dict(
            status="observed",
            provider="github",
            head=head,
            ci=await bounded_ci(github_failures(api, binding, head, checks.get("check_runs", []))),
            checks_truncated=checks.get("total_count", 0) > len(checks.get("check_runs", [])),
            change={k: change.get(k) for k in ("html_url", "state", "merged", "draft", "mergeable_state", "merge_commit_sha")},
            checks=[{k: c.get(k) for k in ("name", "status", "conclusion", "html_url")} for c in checks.get("check_runs", [])],
        )
    raise HTTPException(422, "Select an inspection kind")


async def recovery_option(db, flow, node, execution, admission):
    from .execution_policy import Action
    from .recovery_control import automatic_recovery_enabled

    if node.kind != "story" or node.state not in {"failed", "running", "awaiting_merge"} or not execution:
        return None, "No automatic recovery for this node state; human gates and halts are preserved"
    if not await automatic_recovery_enabled(db, org_id=flow.org_id, flow_id=flow.id):
        return None, "Automatic recovery is disabled by the owner"
    if Action.REPAIR not in admission.policy.allowed_actions or Action.REPAIR in admission.policy.human_gates:
        return None, "Repair requires owner approval"
    if node.state == "failed":
        return "retry_developer", "Existing engine validates settled failure, prerequisites, backoff, budget and attempt limits"
    if execution.pending_action_key or execution.status not in {"runnable", "awaiting_external", "blocked"}:
        return None, "Execution has an outstanding or non-reconcilable action"
    # A recheck may observe a transient dependency recovering. It cannot clear
    # the block, reset a worker, alter a deadline or dispatch an effect itself.
    return "recheck", "Request ordinary engine reconciliation; all execution gates remain in force"


async def queue_guidance(db, flow, check, payload, command_id):
    if payload.release_task_id:
        return await queue_release_guidance(db, flow, check, payload, command_id)
    from src.agentauth.routes import get_agent_runtime

    from .supervisor import bounded_evidence

    node, _ = await node_execution(db, flow, payload.node_id)
    if node.attempts != payload.expected_attempt or node.state not in {"running", "awaiting_merge"}:
        raise HTTPException(409, "Steering target attempt changed")
    snapshot = await bounded_evidence(db, flow)
    if not any(r["node_id"] == node.id and r.get("run_id") == payload.run_id for r in snapshot["nodes"]):
        raise HTTPException(409, "No verified active worker for this steering target")
    original = next((r for r in check.submit["inputs"]["flow"]["nodes"] if r["node_id"] == node.id), None)
    if not original or original.get("attempt") != node.attempts:
        raise HTTPException(409, "Worker was not part of this check's accepted attempt")
    prior = await db.scalar(select(SupervisorGuidance).where(SupervisorGuidance.check_id == check.id, SupervisorGuidance.run_id == payload.run_id))
    if prior:
        return dict(status="existing", command_id=prior.id, delivery_status=prior.status)
    runtime = get_agent_runtime()
    target = await run_in_threadpool(runtime.store.authority.load_execution, invocation_id=payload.run_id, tenant_id=flow.org_id)
    if not target or target.flow_id != flow.id:
        raise HTTPException(409, "Worker flow binding changed")
    registration = await run_in_threadpool(runtime.store._read, f"TENANT#{flow.org_id}", f"REG#{payload.run_id}#{target.current_attempt}")
    if not registration:
        raise HTTPException(409, "Worker control registration unavailable")
    guidance = Guidance(node_id=node.id, run_id=payload.run_id, reason=payload.reason, instruction=payload.instruction, context=payload.context)
    db.add(
        SupervisorGuidance(
            id=command_id,
            org_id=flow.org_id,
            check_id=check.id,
            node_id=node.id,
            run_id=payload.run_id,
            generation=int(registration["generation"]["N"]),
            reason=guidance.reason,
            instruction=guidance.instruction,
            context=guidance.context,
            request_body=json.dumps(
                {"command_id": command_id, "instruction": guidance_text(guidance, flow_id=flow.id, check_id=check.id)}, separators=(",", ":")
            ),
            grant_ref=secrets.token_hex(32),
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
    )
    return dict(status="queued", command_id=command_id, message="Delivery and progress remain unverified")


async def queue_release_guidance(db, flow, check, payload, command_id):
    from datetime import timedelta

    from src.tasks.task_commands import TaskCommands

    node, _ = await node_execution(db, flow, payload.node_id)
    if node.attempts != payload.expected_attempt or node.state not in {"running", "awaiting_merge"}:
        raise HTTPException(409, "Steering target attempt changed")
    original = next((row for row in check.submit["inputs"]["flow"]["nodes"] if row["node_id"] == node.id), None)
    if original is None or original.get("attempt") != node.attempts:
        raise HTTPException(409, "Release worker was not part of this supervisor check")
    observed = await inspect_release_task(flow, check, node, payload.release_task_id)
    if observed["status"] != "observed" or not observed["repair_allowed"]:
        raise HTTPException(409, "No authorized release repair diagnostics to steer")
    repository = task_runtime(get_task_agent_runtime()).repository
    task = await run_in_threadpool(repository.read_task, payload.release_task_id)
    if task["invocation_id"] != payload.run_id:
        raise HTTPException(409, "Release worker invocation changed")
    binding = {
        "flow_id": flow.id,
        "node_id": node.id,
        "attempt": node.attempts,
        "setting_revision": check.setting_revision,
        "plan_version": check.plan_version,
        "check_id": check.id,
    }
    guidance = Guidance(node_id=node.id, run_id=payload.run_id, reason=payload.reason, instruction=payload.instruction, context=payload.context)
    message = (
        f"Flow supervisor ({flow.id}, check {check.id}) advisory for release Task {payload.release_task_id}.\n"
        f"Observed failure: {guidance.reason}\nSuggested repair: {guidance.instruction}\nContext: {guidance.context}\n"
        "Verify current provider evidence. Preserve the original Task acceptance, critical suites, PR approval, "
        "merged revision and deployment gates. This guidance grants no authority."
    )
    try:
        receipt = await run_in_threadpool(
            TaskCommands(repository).admit,
            task_id=payload.release_task_id,
            command_id=command_id,
            kind="input",
            payload={"text": message},
            principal="human:" + check.owner_id,
            tenant=flow.org_id,
            expires_at=repository._clock() + timedelta(minutes=5),
            supervisor_binding=binding,
        )
    except Exception as error:
        from src.tasks.errors import TaskApiError

        if not isinstance(error, TaskApiError):
            raise
        raise HTTPException(error.status, "Release guidance could not be admitted") from None
    return dict(status="queued", command_id=command_id, delivery_status=receipt["status"], message="Task input delivery and repair remain unverified")


async def execute_operation(db, scope, body, *, inspected=None):
    flow, supervisor, check, admission = scope
    payload = body.payload
    request = dict(operation=body.operation, payload=payload.model_dump(exclude_none=True))
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    operation_id = str(uuid5(NAMESPACE_URL, f"supervisor-tool:{check.id}:{body.operation_id}"))
    prior = await db.get(OrchestrationDecision, operation_id)
    if prior:
        value = json.loads(prior.reason)
        if prior.org_id != flow.org_id or prior.flow_id != flow.id or value.get("digest") != digest:
            raise HTTPException(409, "Supervisor operation changed on replay")
        return value["result"]
    count = await db.scalar(
        select(func.count())
        .select_from(OrchestrationDecision)
        .where(
            OrchestrationDecision.org_id == flow.org_id,
            OrchestrationDecision.flow_id == flow.id,
            OrchestrationDecision.kind == KIND,
            OrchestrationDecision.actor_id == "system:flow-supervisor:" + check.id,
        )
    )
    if count >= MAX_OPERATIONS:
        raise HTTPException(409, "Supervisor operation limit reached")
    if body.operation == "inspect":
        result = inspected if inspected is not None else await inspect(db, flow, check, payload)
    elif body.operation == "steer":
        result = await queue_guidance(db, flow, check, payload, operation_id)
    else:
        node, execution = await node_execution(db, flow, payload.node_id)
        # Engine recovery takes node then flow locks. Never wait on the node
        # while holding the flow: a busy engine wins and this check can retry.
        await db.refresh(node, with_for_update={"nowait": True})
        if execution:
            await db.refresh(execution)
        current = fence(node, execution, check)
        action, detail = await recovery_option(db, flow, node, execution, admission)
        if body.operation == "preview":
            result = dict(
                status="preview" if action else "refused",
                preview_id=operation_id,
                fence=current,
                action=action,
                detail=detail,
                expires_at=(datetime.now(UTC) + timedelta(minutes=2)).isoformat(),
            )
        else:
            previous = await db.get(OrchestrationDecision, payload.preview_id)
            value = json.loads(previous.reason) if previous and previous.kind == KIND else {}
            preview = value.get("result", {})
            if (
                not previous
                or previous.org_id != flow.org_id
                or previous.flow_id != flow.id
                or previous.actor_id != "system:flow-supervisor:" + check.id
                or value.get("operation") != "preview"
                or preview.get("fence") != current
                or not action
                or preview.get("action") != action
                or aware(datetime.fromisoformat(preview["expires_at"])) <= datetime.now(UTC)
            ):
                result = dict(status="refused", detail="Recovery preview is stale, unavailable or no longer permitted")
            elif action == "retry_developer":
                from .developer_recovery import recover_developer

                outcome = await recover_developer(db, node, now=datetime.now(UTC))
                result = dict(
                    status="requested" if outcome == "scheduled" else "refused",
                    action=action,
                    detail=outcome,
                    node_state=node.state,
                    message="Normal engine dispatch and verified delivery still required",
                )
            else:
                from .execution_state import ExecutionIdentity, OutcomeKind, PhaseAdvance
                from .execution_store import advance_execution, load_execution

                identity = ExecutionIdentity(
                    org_id=flow.org_id,
                    node_id=node.id,
                    cycle=execution.cycle,
                    accepted_plan_version=execution.accepted_plan_version,
                    claim_id=execution.claim_id,
                    claim_generation=execution.claim_generation,
                )
                # The canonical store owns claim/plan/execution lock ordering.
                loaded = await load_execution(db, identity=identity, for_update=True)
                if loaded is None or loaded.kind is not OutcomeKind.APPLIED or loaded.record is None:
                    result = dict(status="refused", detail="Execution ownership is no longer current")
                else:
                    record = loaded.record
                    outcome = await advance_execution(
                        db,
                        identity=identity,
                        advance=PhaseAdvance(
                            phase=record.phase,
                            status=record.status,
                            expected_revision=current["execution_revision"],
                            next_check_at=datetime.now(UTC),
                            deadline_at=record.deadline_at,
                            progress_note=record.progress_note,
                        ),
                        block=record.block,
                        pending_action_key=record.pending_action_key,
                        notification_receipt_ref=record.notification_receipt_ref,
                        handoff_receipt_ref=record.handoff_receipt_ref,
                    )
                    result = dict(
                        status="requested" if outcome.kind in {OutcomeKind.APPLIED, OutcomeKind.BLOCKED} else "refused",
                        action=action,
                        detail=outcome.kind.value,
                        message="Engine recheck requested; delivery still requires normal engine verification",
                    )
    result = jsonable_encoder(limited(result))
    if len(json.dumps(result).encode()) > 12000:
        result = dict(status="evidence_too_large", message="Select a narrower node inspection; no partial success is asserted")
    db.add(
        OrchestrationDecision(
            id=operation_id,
            org_id=flow.org_id,
            flow_id=flow.id,
            node_id=payload.node_id,
            kind=KIND,
            actor_id="system:flow-supervisor:" + check.id,
            actor_kind="service",
            actor_role="flow_supervisor",
            reason=json.dumps(dict(check_id=check.id, operation=body.operation, digest=digest, result=result)),
        )
    )
    await db.flush()
    return result


@router.post("/supervisor-operation")
async def supervisor_operation(body: Operation, request: Request, db=Depends(get_db)):
    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    repo = task_runtime(get_task_agent_runtime()).repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)
    authorization = await run_in_threadpool(authorize_tool, repo, policies, identity, "flow_supervisor." + body.operation)
    check_id = authorization["task"].get("input_payload", {}).get("inputs", {}).get("supervisor_check_id")
    if not isinstance(check_id, str):
        raise HTTPException(403, "No engine supervisor check binding")
    inspected = None
    if body.operation == "inspect":
        import asyncio

        flow, _, check, _ = await scope_for(
            db, tenant=identity.tenant, principal=identity.canonical_principal, check_id=check_id, task_id=identity.task_id
        )
        # Provider inspection never holds the flow's write lock. Clear incidental
        # ORM evidence updates before reacquiring authority to retain the receipt.
        async with asyncio.timeout(30):
            inspected = await inspect(db, flow, check, body.payload)
        inspected = jsonable_encoder(inspected)
        await db.rollback()
    try:
        scope = await scope_for(
            db, tenant=identity.tenant, principal=identity.canonical_principal, check_id=check_id, task_id=identity.task_id, lock=True
        )
        result = await execute_operation(db, scope, body, inspected=inspected)
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) == "55P03" or getattr(error.orig, "pgcode", None) == "55P03":
            await db.rollback()
            raise HTTPException(409, "Engine is updating this flow; inspect again before requesting recovery") from None
        raise
    # Cancellation, revocation and an owner change can race a slow provider read.
    if await authenticate_task_attempt(request) != identity:
        raise HTTPException(403, "Supervisor Task identity changed")
    await run_in_threadpool(authorize_tool, repo, policies, identity, "flow_supervisor." + body.operation)
    await scope_for(db, tenant=identity.tenant, principal=identity.canonical_principal, check_id=check_id, task_id=identity.task_id)
    await db.commit()
    return result
