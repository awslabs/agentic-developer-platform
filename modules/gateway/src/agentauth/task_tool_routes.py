"""Run-bound authorization for separately deployed generic tool services.

The caller's registered IAM transport is independent of the forwarded worker
identity. Authorization never turns a tool service into the Task's owner.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.agentauth.routes import require_agent_transport
from src.agentauth.task_agent_runtime import get_task_agent_runtime
from src.agentauth.task_runtime_routes import (
    TaskAttemptBody,
    authenticate_task_attempt,
    authenticate_task_settlement,
    require_body_attempt,
    task_runtime,
)
from src.agentauth.task_service_policy import TaskServicePolicyError, TaskServicePolicyStore
from src.agentauth.task_tool_policy import TOOL_PATTERN, TaskToolPolicyError, persona_tools, valid_tools
from src.shared.database import get_db
from src.tasks.human_authority import require_current_owner
from src.tasks.store import TaskStoreError, WorkBindingError, _protected_grant_digest

router = APIRouter(prefix="/internal/v1/agent/task", tags=["task-api"], dependencies=[Depends(require_agent_transport)])


class ToolAuthorizationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str = Field(pattern=r"^1\.0$")
    attempt: TaskAttemptBody
    tool: str = Field(pattern=TOOL_PATTERN)
    cleanup: bool = Field(default=False, strict=True)


def authorize_tool(repo, policies, identity, tool, *, cleanup=False, env=None):
    task = repo.read_task(identity.task_id)
    if (
        not task
        or task.get("scope") != {"tenant": identity.tenant, "canonical_principal": identity.canonical_principal}
        or (task.get("invocation_id"), int(task.get("generation", 0)), task.get("runtime_attempt_id"))
        != (identity.invocation_id, identity.generation, identity.runtime_attempt_id)
    ):
        raise HTTPException(403, "Task tool ownership refused")
    grant = repo._get_authority("TENANT#" + identity.tenant, f"TASK_RUN#{identity.invocation_id}#GEN#{identity.generation:010d}")
    frozen = task.get("tool_grants", [])
    if not grant or not valid_tools(frozen) or frozen != grant.get("tool_grants", []) or _protected_grant_digest(grant) != task.get("grant_digest"):
        raise HTTPException(403, "Task tool grant refused")
    if cleanup:
        # Stop-only exception: even a model-only Task must be able to prove
        # there is no outstanding domain work before terminal settlement.
        # The service must bind every cancelled resource to this verified Task.
        _, operation = tool.split(".")
        if operation != "cancel_jobs" and tool != "code_interpreter.close":
            raise HTTPException(403, "Only Task cleanup is permitted")
    else:
        if (
            task["state"] not in {"accepted", "queued", "running", "waiting_for_input"}
            or time.time() >= datetime.fromisoformat(task["deadline_at"].replace("Z", "+00:00")).timestamp()
        ):
            raise HTTPException(403, "Task no longer authorizes tools")
        policy = policies.get(tenant_id=identity.tenant, canonical_principal_id=identity.canonical_principal)
        if (
            not policy
            or policy.get("status") != "active"
            or not valid_tools(policy.get("allowed_tools", []))
            or task["persona"] not in policy.get("allowed_personas", [])
        ):
            raise HTTPException(403, "Task tool policy refused")
        from src.agentauth.task_setup_policy import admitted_setup_tools
        from src.orchestration.supervisor_tool_scope import admitted_supervisor_tools
        from src.tasks.board_tools import admitted_board_tools

        intrinsic = admitted_board_tools(task) | admitted_setup_tools(task) | admitted_supervisor_tools(task)
        if tool not in frozen or (
            tool not in intrinsic and (tool not in policy.get("allowed_tools", []) or tool not in persona_tools(task["persona"], env))
        ):
            raise HTTPException(403, "Task tool permission refused")
        if tool.startswith("release.") and (
            task["persona"] != "agent-task-gpt-developer"
            or "release" not in task.get("input_payload", {}).get("inputs", {})
            or not isinstance(grant.get("input", {}).get("release_settings"), dict)
        ):
            raise HTTPException(403, "Release Task scope unavailable")
        if tool in {"repository.write", "repository.commit", "validation.run", "change.create"} and "release" in task.get("input_payload", {}).get(
            "inputs", {}
        ):
            from src.tasks.records import task_ops_partition

            release = grant.get("input", {}).get("release_settings", {})
            sources = [
                ref["record_revision"]
                for ref in release.get("configuration", {}).get("sources", [])
                if ref.get("record_type") == "repository_commit"
                and ref.get("record_id") == grant.get("repository_binding", {}).get("binding", {}).get("repository_id")
            ]
            if (
                not release.get("configuration", {}).get("allow_repair")
                or release["configuration"].get("max_repair_attempts", 0) < 1
                or len(sources) != 1
            ):
                raise HTTPException(403, "Release repair is not authorized")
            failure = repo._get(task_ops_partition(identity.task_id), "RELEASE#FAILURE#" + sources[0])
            if not failure or failure.get("binding") != {
                "task_id": identity.task_id,
                "invocation_id": identity.invocation_id,
                "grant_digest": task["grant_digest"],
                "source_revision": sources[0],
            }:
                raise HTTPException(403, "Release failure diagnostics are not retained")
            if tool == "change.create" and not {ref["record_id"] for ref in release["configuration"]["critical_suites"]} <= {
                check.get("name") for check in grant["repository_binding"]["binding"].get("validation_checks", [])
            }:
                raise HTTPException(403, "Release critical suites are not enrolled for validation")
        if tool.startswith("l5."):
            from src.internal.tools_l5 import available_l5_catalogue

            if tool not in {entry["name"] for entry in available_l5_catalogue()["tools"]}:
                raise HTTPException(403, "Task L5 operation unavailable")
        if "repository_binding" in grant:
            from src.agentauth.task_repository_policy import require_current_repository

            try:
                require_current_repository(grant["repository_binding"], policy)
            except (ValueError, TypeError):
                raise HTTPException(403, "Task repository authority unavailable") from None
    # Return only execution input/identity, never protected credentials/budget grants.
    snapshot = {
        key: task[key]
        for key in (
            "task_id",
            "invocation_id",
            "generation",
            "version",
            "runtime_attempt_id",
            "scope",
            "persona",
            "state",
            "input_payload",
            "deadline_at",
            "tool_grants",
        )
        if key in task
    }
    snapshot["version"] = int(task["version"])
    if not cleanup and "repository_binding" in grant:
        snapshot["repository_binding"] = grant["repository_binding"]
    if not cleanup and "publication_target" in grant:
        snapshot["publication_target"] = grant["publication_target"]
    return {
        "schema_version": "1.0",
        "identity": {
            key: getattr(identity, key) for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id", "tenant", "canonical_principal")
        },
        "task": snapshot,
    }


@router.post("/tool-authorize")
async def tool_authorize(body: ToolAuthorizationBody, request: Request, db: AsyncSession = Depends(get_db)):
    authenticate = authenticate_task_settlement if body.cleanup else authenticate_task_attempt
    identity = await authenticate(request)
    require_body_attempt(identity, body.attempt)
    if not body.cleanup:
        await require_current_owner(db, tenant=identity.tenant, principal=identity.canonical_principal)
    runtime = get_task_agent_runtime()
    repo = task_runtime(runtime, stop_only=body.cleanup).repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)
    try:
        result = await run_in_threadpool(authorize_tool, repo, policies, identity, body.tool, cleanup=body.cleanup)
        if await authenticate(request) != identity:
            raise HTTPException(403, "Task tool identity changed")
        return result
    except (TaskToolPolicyError, TaskServicePolicyError, WorkBindingError):
        raise HTTPException(403, "Task tool authority unavailable") from None


class ReleaseInspectBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0"]
    attempt: TaskAttemptBody
    operation_id: str = Field(min_length=1, max_length=200)
    operation: Literal["inspect"]
    payload: dict = Field(max_length=0)


@router.post("/release-inspect")
async def release_inspect(body: ReleaseInspectBody, request: Request, db: AsyncSession = Depends(get_db)):
    import httpx

    from src.agentauth.github_operations import OperationRefusedError
    from src.agentauth.github_provider import ProviderUnavailableError
    from src.agentauth.task_release_dispatch import reconcile_release_dispatch, release_dispatch_journal
    from src.agentauth.task_release_evidence import retain_failure_evidence, retain_workflow_evidence
    from src.agentauth.task_release_provider import inspect_release as inspect_github_release
    from src.agentauth.task_release_repair_approval import retain_merged_repair, retain_repair_approval
    from src.agentauth.task_release_repair_candidate import repair_candidate
    from src.agentauth.task_release_repair_review import observe_repair_review
    from src.agentauth.task_release_settings import validate_frozen_release_settings
    from src.agentauth.task_release_target import bind_release_observation, release_terminal_target, resolve_release_target
    from src.orchestration.review_cycle import CycleBlockedError

    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    repo = task_runtime(get_task_agent_runtime()).repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)

    async def authorize():
        if await authenticate_task_attempt(request) != identity:
            raise HTTPException(403, "Task release identity changed")
        db.expire_all()
        await require_current_owner(db, tenant=identity.tenant, principal=identity.canonical_principal)
        await run_in_threadpool(authorize_tool, repo, policies, identity, "release.inspect")

    await authorize()
    task = await run_in_threadpool(repo.read_task, identity.task_id)
    grant = await run_in_threadpool(
        repo._get_authority, "TENANT#" + identity.tenant, f"TASK_RUN#{identity.invocation_id}#GEN#{identity.generation:010d}"
    )
    if not grant or _protected_grant_digest(grant) != task.get("grant_digest"):
        raise HTTPException(403, "Release Task grant changed")
    frozen, repository = grant.get("input", {}).get("release_settings"), grant.get("repository_binding")
    if not validate_frozen_release_settings(
        frozen, selection=task["input_payload"]["inputs"]["release"], scope=grant.get("input", {}).get("work_scope"), repository=repository
    ):
        raise HTTPException(403, "Release selection is unavailable")
    try:
        result = await inspect_github_release(
            db=db,
            tenant=identity.tenant,
            release=frozen,
            repository=repository,
            reauthorize=authorize,
            correlation=identity.task_id,
            journal=await run_in_threadpool(release_dispatch_journal, repo, identity, task, frozen, repository["binding"]),
        )
        if frozen["pipeline"].get("release_contract") is not None:
            physical = await resolve_release_target(db, identity=identity, frozen=frozen, scope=grant["input"]["work_scope"])
            bind_release_observation(result, physical, frozen)
        await authorize()
        if result.get("physical_identity") is not None:
            reconciled = await run_in_threadpool(reconcile_release_dispatch, repo, identity, task, frozen, result)
            if reconciled is not None:
                result["dispatch_reconciliation"] = reconciled
                await release_terminal_target(db, identity=identity, observation=result)
        await run_in_threadpool(retain_failure_evidence, repo, identity, task, frozen, result)
        await run_in_threadpool(retain_workflow_evidence, repo, identity, task, frozen, result)
        if frozen["configuration"]["allow_repair"] and frozen["configuration"].get("max_repair_attempts", 0) >= 1:
            from src.agentauth.task_publication_service import KEY as PUBLICATION_KEY
            from src.tasks.records import task_ops_partition

            failure = await run_in_threadpool(repo._get, task_ops_partition(identity.task_id), "RELEASE#FAILURE#" + result["source_revision"])
            publication = await run_in_threadpool(repo._get, task_ops_partition(identity.task_id), PUBLICATION_KEY) if failure else None
            if publication is not None:
                if not isinstance(publication, dict):
                    raise OperationRefusedError("Release repair publication is invalid")
                if publication.get("operation_status") == "confirmed":
                    result["repair_review"] = await observe_repair_review(
                        db=db,
                        tenant=identity.tenant,
                        task_id=identity.task_id,
                        release=frozen,
                        repository=repository,
                        publication=publication,
                        reauthorize=authorize,
                    )
                    review = result["repair_review"]
                    if review["status"] == "awaiting_review" and review["approval_gate"] == "policy_observed":
                        await authorize()
                        await run_in_threadpool(retain_repair_approval, repo, identity, task, frozen, publication, review)
                    if (
                        review["status"] == "merged_unverified"
                        and review["approval"] == "review_observed_on_head"
                        and review["merged_revision_checks"]["status"] == "passed"
                    ):
                        approval = await run_in_threadpool(
                            repo._get, task_ops_partition(identity.task_id), "RELEASE#REPAIR_APPROVAL#" + result["source_revision"]
                        )
                        candidate, correlation = repair_candidate(
                            task=task,
                            frozen=frozen,
                            repository=repository,
                            failure=failure,
                            observation=result,
                            review=review,
                            approval_receipt=approval,
                        )
                        await authorize()
                        await run_in_threadpool(retain_merged_repair, repo, identity, task, frozen, repository, approval, review)
                        repaired = await inspect_github_release(
                            db=db,
                            tenant=identity.tenant,
                            release=candidate,
                            repository=repository,
                            reauthorize=authorize,
                            correlation=correlation,
                            journal=await run_in_threadpool(release_dispatch_journal, repo, identity, task, candidate, repository["binding"]),
                        )
                        if repaired.get("observed_run") is not None:
                            physical = await resolve_release_target(db, identity=identity, frozen=candidate, scope=grant["input"]["work_scope"])
                            bind_release_observation(repaired, physical, candidate)
                            await authorize()
                            reconciled = await run_in_threadpool(reconcile_release_dispatch, repo, identity, task, candidate, repaired)
                            if reconciled is not None:
                                repaired["dispatch_reconciliation"] = reconciled
                                await release_terminal_target(db, identity=identity, observation=repaired)
                            await run_in_threadpool(retain_failure_evidence, repo, identity, task, candidate, repaired)
                            await run_in_threadpool(retain_workflow_evidence, repo, identity, task, candidate, repaired)
                        result["repair_preflight"] = repaired
                        await authorize()
                else:
                    result["repair_review"] = {"status": "publication_unconfirmed"}
        return {"schema_version": "1.0", "task_id": identity.task_id, "operation_id": body.operation_id, "result": result}
    except (
        OperationRefusedError,
        ProviderUnavailableError,
        CycleBlockedError,
        TaskStoreError,
        WorkBindingError,
        TaskToolPolicyError,
        TaskServicePolicyError,
        httpx.HTTPError,
        ValueError,
    ):
        raise HTTPException(409, "Release provider preflight is unverified") from None


class ReleaseDispatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0"]
    attempt: TaskAttemptBody
    operation_id: str = Field(min_length=1, max_length=200)
    operation: Literal["dispatch"]
    payload: dict = Field(max_length=0)


@router.post("/release-dispatch")
async def release_dispatch(body: ReleaseDispatchBody, request: Request, db: AsyncSession = Depends(get_db)):
    import httpx

    from src.agentauth.github_operations import OperationRefusedError
    from src.agentauth.github_provider import ProviderUnavailableError
    from src.agentauth.task_release_dispatch import release_dispatch_journal, reserve_release_dispatch, retain_undispatched_release
    from src.agentauth.task_release_provider import dispatch_release as dispatch_github_release
    from src.agentauth.task_release_provider import inspect_release as inspect_github_release
    from src.agentauth.task_release_repair_approval import retain_merged_repair
    from src.agentauth.task_release_repair_candidate import repair_candidate
    from src.agentauth.task_release_repair_review import observe_repair_review
    from src.agentauth.task_release_settings import validate_frozen_release_settings
    from src.agentauth.task_release_target import reconcile_previous_target, release_undispatched_target, resolve_release_target
    from src.orchestration.environment_leases import LeaseHolder, LeaseOutcomeKind, acquire_lease
    from src.orchestration.review_cycle import CycleBlockedError
    from src.tasks.records import task_ops_partition

    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    repo = task_runtime(get_task_agent_runtime()).repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)

    async def authorize():
        if await authenticate_task_attempt(request) != identity:
            raise HTTPException(403, "Task release identity changed")
        db.expire_all()
        await require_current_owner(db, tenant=identity.tenant, principal=identity.canonical_principal)
        await run_in_threadpool(authorize_tool, repo, policies, identity, "release.dispatch")

    await authorize()
    task = await run_in_threadpool(repo.read_task, identity.task_id)
    grant = await run_in_threadpool(
        repo._get_authority, "TENANT#" + identity.tenant, f"TASK_RUN#{identity.invocation_id}#GEN#{identity.generation:010d}"
    )
    if not grant or _protected_grant_digest(grant) != task.get("grant_digest"):
        raise HTTPException(403, "Release Task grant changed")
    frozen, repository = grant.get("input", {}).get("release_settings"), grant.get("repository_binding")
    if not validate_frozen_release_settings(
        frozen, selection=task["input_payload"]["inputs"]["release"], scope=grant.get("input", {}).get("work_scope"), repository=repository
    ):
        raise HTTPException(403, "Release selection is unavailable")
    try:
        result = await inspect_github_release(
            db=db,
            tenant=identity.tenant,
            release=frozen,
            repository=repository,
            reauthorize=authorize,
            correlation=identity.task_id,
            journal=await run_in_threadpool(release_dispatch_journal, repo, identity, task, frozen, repository["binding"]),
        )
        response = {
            "schema_version": "1.0",
            "task_id": identity.task_id,
            "operation_id": body.operation_id,
            "operation_status": "unknown",
            "result": result,
        }
        correlation = identity.task_id
        repair_attempt = 0
        if result.get("observed_run") is not None:
            if (
                not frozen["configuration"].get("allow_repair")
                or frozen["configuration"].get("max_repair_attempts", 0) < 1
                or result["observed_run"].get("conclusion")
                not in {
                    "failure",
                    "timed_out",
                    "action_required",
                    "startup_failure",
                }
            ):
                return response
            from src.agentauth.task_publication_service import KEY as PUBLICATION_KEY

            partition = task_ops_partition(identity.task_id)
            failure = await run_in_threadpool(repo._get, partition, "RELEASE#FAILURE#" + result["source_revision"])
            publication = await run_in_threadpool(repo._get, partition, PUBLICATION_KEY) if failure else None
            if not isinstance(publication, dict) or publication.get("operation_status") != "confirmed":
                return response
            review = await observe_repair_review(
                db=db,
                tenant=identity.tenant,
                task_id=identity.task_id,
                release=frozen,
                repository=repository,
                publication=publication,
                reauthorize=authorize,
            )
            if review["status"] != "merged_unverified" or review["merged_revision_checks"]["status"] != "passed":
                return response
            approval = await run_in_threadpool(repo._get, partition, "RELEASE#REPAIR_APPROVAL#" + result["source_revision"])
            frozen, correlation = repair_candidate(
                task=task, frozen=frozen, repository=repository, failure=failure, observation=result, review=review, approval_receipt=approval
            )
            repair_attempt = 1
            await authorize()
            await run_in_threadpool(retain_merged_repair, repo, identity, task, grant["input"]["release_settings"], repository, approval, review)
            result = await inspect_github_release(
                db=db,
                tenant=identity.tenant,
                release=frozen,
                repository=repository,
                reauthorize=authorize,
                correlation=correlation,
                journal=await run_in_threadpool(release_dispatch_journal, repo, identity, task, frozen, repository["binding"]),
            )
            response["result"] = result
            if result.get("observed_run") is not None:
                return response
        physical = await resolve_release_target(db, identity=identity, frozen=frozen, scope=grant["input"]["work_scope"])
        result["physical_identity"] = {"status": "verified", "target_key": physical.canonical_key, "verified_at": physical.evidence.verified_at}
        await reconcile_previous_target(db, repository_store=repo, identity=identity, physical=physical, repository=repository, reauthorize=authorize)
        await authorize()
        outcome = await acquire_lease(
            db,
            target=physical,
            holder=LeaseHolder(identity.tenant, "task:" + identity.task_id, identity.generation),
            manifest_entry_id=frozen["configuration"]["pipeline"]["record_id"],
            release_ref=result["source_revision"],
        )
        if outcome.kind is not LeaseOutcomeKind.APPLIED:
            raise OperationRefusedError("Release target is already held")
        dispatch, created = await run_in_threadpool(
            reserve_release_dispatch, repo, identity, task, frozen, result, outcome.lease, repair_attempt=repair_attempt
        )
        if not created:
            await db.rollback()
            return response
        await db.commit()
        effect_started = False

        def on_effect():
            nonlocal effect_started
            effect_started = True

        try:
            await dispatch_github_release(
                db=db,
                tenant=identity.tenant,
                release=frozen,
                repository=repository,
                preflight=result,
                reauthorize=authorize,
                correlation=correlation,
                on_effect=on_effect,
            )
        except Exception:
            if not effect_started:
                await run_in_threadpool(retain_undispatched_release, repo, task, dispatch)
                await release_undispatched_target(db, identity=identity, binding=dispatch["binding"])
            raise
        return response
    except (
        OperationRefusedError,
        ProviderUnavailableError,
        CycleBlockedError,
        TaskStoreError,
        WorkBindingError,
        TaskToolPolicyError,
        TaskServicePolicyError,
        httpx.HTTPError,
        ValueError,
    ):
        await db.rollback()
        raise HTTPException(409, "Release dispatch requires reconciliation or current authority") from None


# These operations are trusted-host calls, never model-visible tools. The host
# retains owner_token; only the public receipt is sent to the SDK child.
class ToolClaimBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    action: Literal["claim"]
    attempt: TaskAttemptBody
    turn_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    call_id: str = Field(min_length=1, max_length=200)
    tool: str = Field(pattern=TOOL_PATTERN)
    arguments: dict = Field(max_length=128)


class ToolSettleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    action: Literal["settle"]
    attempt: TaskAttemptBody
    call_id: str = Field(min_length=1, max_length=200)
    owner_token: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    status: Literal["confirmed", "unknown", "rejected"]
    content: str | None = Field(default=None, max_length=32768)
    is_error: bool = Field(default=False, strict=True)


def tool_journal(identity):
    from src.agentauth.task_tool_policy import codex_tool_name
    from src.agentauth.task_tool_receipts import TaskToolReceipts

    repo = task_runtime(get_task_agent_runtime()).repository
    task = repo.read_task(identity.task_id)
    if not task or not valid_tools(task.get("tool_grants", [])):
        raise HTTPException(403, "Task tool grants unavailable")
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)
    return TaskToolReceipts(
        repo,
        authorize=lambda current, tool: authorize_tool(repo, policies, current, tool),
        catalogue={tool: codex_tool_name(tool) for tool in task.get("tool_grants", [])},
        clock=repo._clock,
    )


def public_tool_receipt(row):
    return {
        key: row[key]
        for key in (
            "schema_version",
            "task_id",
            "turn_id",
            "call_id",
            "tool",
            "request_digest",
            "operation_status",
            "automatic_replay_permitted",
            "content",
            "is_error",
        )
        if key in row
    }


@router.post("/tool-operation")
async def tool_operation(body: Annotated[ToolClaimBody | ToolSettleBody, Field(discriminator="action")], request: Request):
    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    try:
        journal = await run_in_threadpool(tool_journal, identity)
        if body.action == "claim":
            row, created = await run_in_threadpool(
                journal.claim, identity=identity, turn_id=body.turn_id, call_id=body.call_id, tool=body.tool, arguments=body.arguments
            )
            result = {"schema_version": "1.0", "action": "claim", "created": created, "receipt": public_tool_receipt(row)}
            if created:
                result["owner_token"] = row["owner_token"]
        else:
            row = await run_in_threadpool(
                journal.settle,
                identity=identity,
                call_id=body.call_id,
                owner_token=body.owner_token,
                status=body.status,
                content=body.content,
                is_error=body.is_error,
            )
            result = {"schema_version": "1.0", "action": "settle", "receipt": public_tool_receipt(row)}
        if await authenticate_task_attempt(request) != identity:
            raise HTTPException(403, "Task tool identity changed")
        return result
    except (TaskToolPolicyError, TaskServicePolicyError, WorkBindingError):
        raise HTTPException(403, "Task tool authority unavailable") from None
    except TaskStoreError:
        raise HTTPException(409, "Task tool operation could not be confirmed") from None


class RepositorySourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    attempt: TaskAttemptBody
    index: int = Field(default=0, ge=0, le=63, strict=True)


@router.post("/repository-source")
async def repository_source(body: RepositorySourceBody, request: Request, db=Depends(get_db)):
    """Trusted-host transfer; the SDK receives workspace tools, not this route."""
    from botocore.exceptions import BotoCoreError, ClientError

    from src.agentauth.github_operations import OperationRefusedError
    from src.agentauth.task_background import provider_async_requested
    from src.agentauth.task_repository_source import authorize_source_connection, fetch_task_source
    from src.agentauth.task_source_staging import TaskSourceStaging
    from src.tasks.routes import get_store

    asynchronous = provider_async_requested(request)
    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    artifacts = get_store()
    repo = artifacts.repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)
    staging = TaskSourceStaging(
        repo, s3=artifacts.s3, bucket=artifacts.bucket, authorize=lambda current, tool: authorize_tool(repo, policies, current, tool)
    )

    async def reauthorize():
        if await authenticate_task_attempt(request) != identity:
            raise HTTPException(403, "Task source identity changed")
        await require_current_owner(db, tenant=identity.tenant, principal=identity.canonical_principal)
        await run_in_threadpool(authorize_tool, repo, policies, identity, "repository.read")

    try:
        await reauthorize()
        row = await run_in_threadpool(staging.read, identity)
        if row is None:
            if body.index != 0:
                raise HTTPException(409, "Task source must be initialized first")
            from functools import partial

            from src.agentauth.task_background import RequestProof, launch
            from src.agentauth.task_source_preparation import TaskSourcePreparation
            from src.shared.database import get_session_factory

            authorization = await run_in_threadpool(authorize_tool, repo, policies, identity, "repository.read")
            proof = RequestProof.capture(request, identity, authorization["task"]["deadline_at"])

            async def fetch(**kwargs):
                check = kwargs["reauthorize"]
                async with get_session_factory()() as session:

                    async def current():
                        await proof.reauthorize()
                        session.expire_all()
                        await require_current_owner(session, tenant=identity.tenant, principal=identity.canonical_principal)
                        await check()

                    return await fetch_task_source(db=session, tenant=identity.tenant, **{**kwargs, "reauthorize": current})

            if asynchronous:
                pending = await TaskSourcePreparation(staging, fetch=fetch).request(
                    identity, attempt=body.attempt.model_dump(), deadline_at=proof.deadline_at, launch=partial(launch, request.app)
                )
                if pending is not None:
                    return JSONResponse(status_code=202, content=jsonable_encoder(pending))
            else:
                # Existing Jobs keep the original200-only transport during a
                # gateway/worker rollout. New workers explicitly negotiate202.
                archive = await fetch(frozen=authorization["task"]["repository_binding"], reauthorize=reauthorize)
                await run_in_threadpool(staging.stage, identity, archive)
        authorization = await run_in_threadpool(authorize_tool, repo, policies, identity, "repository.read")
        await authorize_source_connection(db=db, tenant=identity.tenant, binding=authorization["task"]["repository_binding"]["binding"])
        result = await run_in_threadpool(staging.chunk, identity, index=body.index)
        await reauthorize()
        return result
    except (TaskStoreError, WorkBindingError, TaskToolPolicyError, TaskServicePolicyError, OperationRefusedError, BotoCoreError, ClientError):
        raise HTTPException(409, "Task source transfer could not be confirmed") from None


class RepositoryPublicationBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0"]
    attempt: TaskAttemptBody
    artifact_id: str = Field(pattern=r"^art_[0-9a-f-]{36}$")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    title: str = Field(min_length=1, max_length=255)
    body: str = Field(max_length=16384)


@router.post("/repository-publication")
async def repository_publication(body: RepositoryPublicationBody, request: Request, db=Depends(get_db)):
    """Publish only a trusted host manifest backed by configured check receipts."""
    from botocore.exceptions import BotoCoreError, ClientError

    from src.agentauth.github_operations import OperationRefusedError
    from src.agentauth.task_publication_service import TaskPublicationService
    from src.agentauth.task_repository_publication import publish_task_change
    from src.agentauth.task_source_staging import TaskSourceStaging
    from src.agentauth.task_validation_evidence import TaskValidationEvidence
    from src.tasks.read_store import TaskStoreError as ArtifactStoreError
    from src.tasks.routes import get_store

    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    artifacts = get_store()
    repo = artifacts.repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)

    def authorize(current, tool):
        return authorize_tool(repo, policies, current, tool)

    from functools import partial

    from src.agentauth.task_background import RequestProof, launch, provider_async_requested, require_capacity
    from src.shared.database import get_session_factory

    await require_current_owner(db, tenant=identity.tenant, principal=identity.canonical_principal)
    task = (await run_in_threadpool(authorize, identity, "change.create"))["task"]
    proof = RequestProof.capture(request, identity, task["deadline_at"])

    async def publisher(**kwargs):
        check = kwargs["reauthorize"]
        async with get_session_factory()() as session:

            async def reauthorize():
                await proof.reauthorize()
                session.expire_all()
                await require_current_owner(session, tenant=identity.tenant, principal=identity.canonical_principal)
                await check()

            return await publish_task_change(db=session, **{**kwargs, "reauthorize": reauthorize})

    service = TaskPublicationService(
        repo,
        artifacts=artifacts,
        staging=TaskSourceStaging(repo, s3=artifacts.s3, bucket=artifacts.bucket, authorize=authorize),
        validations=TaskValidationEvidence(repo, artifacts=artifacts, authorize=authorize),
        authorize=authorize,
        publisher=publisher,
    )
    asynchronous = provider_async_requested(request)
    try:
        if asynchronous:
            if await run_in_threadpool(service.read, identity) is None:
                require_capacity(request.app)
            result = await service.request(
                identity,
                attempt=body.attempt.model_dump(),
                deadline_at=proof.deadline_at,
                launch=partial(launch, request.app),
                **body.model_dump(exclude={"schema_version", "attempt"}),
            )
        else:
            result = await service.execute(identity, **body.model_dump(exclude={"schema_version", "attempt"}))
        if await authenticate_task_attempt(request) != identity:
            raise HTTPException(403, "Task publication identity changed")
        return provider_response(result)
    except (
        TaskStoreError,
        ArtifactStoreError,
        WorkBindingError,
        TaskToolPolicyError,
        TaskServicePolicyError,
        OperationRefusedError,
        BotoCoreError,
        ClientError,
    ):
        raise HTTPException(409, "Task publication could not be confirmed; do not replay") from None


class RepositoryCompletionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0"]
    attempt: TaskAttemptBody


async def verify_developer_completion(request, identity, db, *, operation="repository-completion", request_digest=None):
    from src.agentauth.task_completion_service import TaskCompletionService
    from src.agentauth.task_publication_service import TaskPublicationService
    from src.agentauth.task_repository_publication import observe_task_change
    from src.agentauth.task_source_staging import TaskSourceStaging
    from src.agentauth.task_validation_evidence import TaskValidationEvidence
    from src.tasks.routes import get_store

    artifacts = get_store()
    repo = artifacts.repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)

    def authorize(current, tool):
        return authorize_tool(repo, policies, current, tool)

    from functools import partial

    from src.agentauth.task_background import RequestProof, launch, provider_async_requested
    from src.shared.database import get_session_factory

    await require_current_owner(db, tenant=identity.tenant, principal=identity.canonical_principal)
    snapshot = await run_in_threadpool(repo.read_task, identity.task_id)
    if "release" in snapshot.get("input_payload", {}).get("inputs", {}):
        from src.agentauth.task_release_completion import require_release_completion

        await run_in_threadpool(authorize, identity, "release.inspect")
        await run_in_threadpool(require_release_completion, repo, identity, snapshot)
        if await authenticate_task_attempt(request) != identity:
            raise HTTPException(403, "Completion identity changed")
        return {"schema_version": "1.0", "task_id": identity.task_id, "status": "verified", "completion_kind": "release"}
    task = (await run_in_threadpool(authorize, identity, "change.create"))["task"]
    proof = RequestProof.capture(request, identity, task["deadline_at"])

    async def observe(**kwargs):
        check = kwargs["reauthorize"]
        async with get_session_factory()() as session:

            async def reauthorize():
                await proof.reauthorize()
                session.expire_all()
                await require_current_owner(session, tenant=identity.tenant, principal=identity.canonical_principal)
                await check()

            return await observe_task_change(db=session, **{**kwargs, "reauthorize": reauthorize})

    publication = TaskPublicationService(
        repo,
        artifacts=artifacts,
        staging=TaskSourceStaging(repo, s3=artifacts.s3, bucket=artifacts.bucket, authorize=authorize),
        validations=TaskValidationEvidence(repo, artifacts=artifacts, authorize=authorize),
        authorize=authorize,
        publisher=None,
    )
    attempt = {
        "run": {key: getattr(identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": identity.runtime_attempt_id,
    }
    service = TaskCompletionService(publication, observe=observe)
    if provider_async_requested(request):
        result = await service.request(
            identity,
            attempt=attempt,
            deadline_at=proof.deadline_at,
            launch=partial(launch, request.app),
            operation=operation,
            request_digest=request_digest,
        )
    else:
        result = await service.execute(identity, operation=operation, request_digest=request_digest)
    if await authenticate_task_attempt(request) != identity:
        raise HTTPException(403, "Completion identity changed")
    return result


@router.post("/repository-completion")
async def repository_completion(body: RepositoryCompletionBody, request: Request, db=Depends(get_db)):
    from src.agentauth.github_operations import OperationRefusedError

    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    try:
        return provider_response(await verify_developer_completion(request, identity, db))
    except (TaskStoreError, OperationRefusedError):
        return {"schema_version": "1.0", "task_id": identity.task_id, "status": "unverified"}


def provider_response(result):
    if result.get("operation_status") == "pending":
        return JSONResponse(status_code=202, content=jsonable_encoder(result))
    return result
