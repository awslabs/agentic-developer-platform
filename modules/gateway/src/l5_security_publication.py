"""One owner-authorized publication phase for an already validated repair.

The old Task, publication journal and continuation remain immutable. The new
phase has one durable send claim; an unknown outcome can never send again.
"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from l5_services.continuum_attempts import has_effect_intent, resolve_row
from l5_services.security_remediation import public_receipt, selection
from starlette.concurrency import run_in_threadpool

from src.agentauth import task_publication_continuation as core
from src.agentauth.task_publication_audits import read_snapshot
from src.l5_continuation_context import aware, digest, fence, intent, refused
from src.products.models import Product, ProductOperation, Project
from src.tasks.records import payload_digest
from src.tasks.store import TaskStore, TaskStoreError

OPERATION = "publishRetainedTaskChange"
SCHEMA = "remediation-publication-phase/v1"
TICK_SECONDS = 300
LEASE_SECONDS = 330


def identifier(tenant, task_id):
    # A new idempotency key must not create a replacement for an unknown send.
    return str(uuid5(NAMESPACE_URL, OPERATION + ":" + digest([tenant, task_id])))


def status(job):
    saved = job.receipt or {}
    plan = job.request["plan"]
    from src.agentauth.task_publication_diagnostics import PublicationDiagnostic

    diagnostic = saved.get("diagnostic")
    safe_diagnostic = PublicationDiagnostic.model_validate(diagnostic).model_dump() if diagnostic else None
    return {
        "schema": SCHEMA,
        **({"diagnostic": safe_diagnostic} if safe_diagnostic else {}),
        "operation_id": job.id,
        "source_task_id": plan["source_task_id"],
        "state": job.state,
        "reason_code": saved.get("reason_code"),
        "updated_at": aware(job.updated_at).isoformat(),
        "expires_at": aware(job.expires_at).isoformat(),
        "retained_validation_count": len(plan["validation_receipts"]),
        "retained_check_count": len({item["check"] for item in plan["validation_receipts"]}),
        "task_resumed": False,
        "validation_reexecuted": False,
    }


async def read_job(db, actor, run, task_id, request, *, lock=False):
    job = await db.get(ProductOperation, (actor.org_id, identifier(actor.org_id, task_id)), populate_existing=True, with_for_update=lock)
    if job is not None and (
        job.operation != OPERATION
        or job.actor_id != actor.user_id
        or (job.product_id, job.project_id) != (run.product_id, run.project_id)
        or job.request_hash != digest(job.request)
        or job.request.get("run_id") != run.run_id
        or job.request.get("configuration_id") != run.configuration_id
        or job.request.get("task_request_sha256") != digest(request)
        or job.request.get("plan", {}).get("source_task_id") != task_id
    ):
        raise refused("remediation_publication_changed")
    return job


async def retained_plan(actor, run, task_id, *, audit_snapshot=None):
    from src.tasks.routes import get_store

    def read():
        repository = TaskStore()
        try:
            snapshot = read_snapshot(repository, task_id)
        except ValueError as error:
            raise refused("remediation_publication_audit_required") from error
        if audit_snapshot is not None and audit_snapshot != snapshot:
            raise refused("remediation_publication_evidence_changed")
        if not snapshot:
            raise refused("remediation_publication_audit_required")
        return core.prepare(
            repository,
            artifacts=get_store(),
            task_id=task_id,
            tenant=actor.org_id,
            principal="human:" + actor.user_id,
            product_id=run.product_id,
            project_id=run.project_id,
            audit_snapshot=snapshot,
        )

    return await run_in_threadpool(read)


async def authorize_owner(backend, run, request, frozen, *, read_only=False):
    from src.admin.membership_revocation import require_not_revoked_context
    from src.agentauth.task_repository_policy import require_current_repository
    from src.agentauth.task_service_policy import TaskServicePolicyStore
    from src.auth.l5_owner_delegation import _owner
    from src.tasks.http import flag_enabled

    await fence(backend.db, read_only=read_only)
    await require_not_revoked_context(backend.actor, backend.db)
    configuration, version = await _owner(backend, run.product_id, run.project_id, "security")
    if configuration.configuration_id != run.configuration_id:
        raise refused("remediation_publication_disabled")
    if not read_only:
        if not flag_enabled("ADP_TASK_API_ADMISSION_ENABLED") or not flag_enabled("ADP_TASK_API_WORKER_ENABLED"):
            raise refused("remediation_publication_paused")
        if version.settings.get("enabled") is not True or "vulnerability_remediation" not in version.settings.get("capabilities", []):
            raise refused("remediation_publication_disabled")
    policy = await run_in_threadpool(TaskServicePolicyStore().get, tenant_id=run.tenant_id, canonical_principal_id="human:" + backend.actor.user_id)
    if (
        not policy
        or policy.get("status") != "active"
        or request["persona"] not in policy.get("allowed_personas", [])
        or not {"submit", "read", "artifacts"}.issubset(policy.get("task_scopes", []))
    ):
        raise refused("remediation_task_not_enrolled")
    require_current_repository(frozen, policy)


async def authorize(backend, run, task_id, request, frozen, *, read_only=False, lock_sources=True):
    from src.l5_security_remediation import task_observation

    await authorize_owner(backend, run, request, frozen, read_only=read_only)
    # Recovery still requires a failed Task; completed-Task amendments have a
    # distinct native evidence reader and cannot enter this publication path.
    observed = await task_observation(backend.actor, run, task_id, request, db=backend.db, lock_sources=lock_sources)
    if observed.get("state") != "failed" or observed.get("validated_commit"):
        raise refused("remediation_publication_task_changed")


async def decorate(backend, run, receipt, *, lock_sources=True):
    from src.l5_security_publication_amendment import decorate as amendment_view

    receipt = await amendment_view(backend, run, receipt, lock_sources=lock_sources)
    task_id = receipt.get("task_id")
    if not task_id:
        return receipt
    job = await read_job(backend.db, backend.actor, run, task_id, receipt["task_request"])
    if job is not None:
        from src.l5_security_publication_ref_recovery import decorate as recovery_view

        return await recovery_view(backend, run, {**receipt, "publication_phase": status(job)}, job, lock_sources=lock_sources)
    if (receipt.get("task_observation") or {}).get("state") != "failed" or has_effect_intent(receipt):
        return receipt
    try:
        # Eligibility is read-only. Admission verifies the complete plan again.
        await retained_plan(backend.actor, run, task_id)
    except Exception:
        return receipt
    return {**receipt, "publication_recovery_available": True}


async def start(backend, product_id, project_id, result_id, artifact_id, *, attempt_id=None):
    from src.l5_security_continuation import AUTHORIZATION_SECONDS, enqueue
    from src.l5_security_continuation import decorate as continuation_view
    from src.l5_security_continuation import status as continuation_status
    from src.l5_security_remediation import task_observation

    store = await backend.result_store(product_id, project_id, "security")
    _, run, _ = await selection(store, result_id, artifact_id)
    root, row, children = await resolve_row(
        backend.db, (run.tenant_id, result_id, artifact_id), backend.actor.user_id, attempt_id=attempt_id, write=True
    )
    if row is not (children[-1] if children else root):
        raise refused("remediation_attempt_superseded")
    for model, selected_id in ((Product, product_id), (Project, project_id)):
        if await backend.db.get(model, (run.tenant_id, selected_id), with_for_update=True, populate_existing=True) is None:
            raise refused()
    receipt = deepcopy(row.receipt)
    task_id = receipt.get("task_id")
    if not task_id:
        raise refused("remediation_task_required")
    await task_observation(backend.actor, run, task_id, receipt["task_request"], db=backend.db)
    existing = await read_job(backend.db, backend.actor, run, task_id, receipt["task_request"], lock=True)
    if existing is not None:
        from src.l5_security_publication_ref_recovery import eligible
        from src.l5_security_publication_ref_recovery import identifier as recovery_identifier
        from src.l5_security_publication_ref_recovery import start as recover

        recovery = await backend.db.get(ProductOperation, (run.tenant_id, recovery_identifier(run.tenant_id, existing.id)))
        if eligible(existing) or recovery is not None:
            return await recover(backend, run, row, existing, attempt_id=attempt_id)
        # Repeated POST returns the original phase without a new deadline/send.
        return await store.security_remediation_continuation(run, result_id, artifact_id, public_receipt(receipt), attempt_id=attempt_id)
    if has_effect_intent(receipt):
        raise refused("remediation_effect_reconciliation_required")
    old = receipt.get("continuation")
    if old:
        await continuation_view(backend, run, result_id, artifact_id, public_receipt(receipt), attempt_id=attempt_id)
        stopped = await backend.db.get(ProductOperation, (run.tenant_id, old.get("operation_id")), populate_existing=True)
        if (
            stopped is None
            or stopped.state != "blocked"
            or (stopped.receipt or {}).get("reason_code") not in {"remediation_task_stopped", "task_failed"}
        ):
            raise refused("remediation_continuation_not_stopped")
        # A native operator/security stop is not a publication recovery consent.
    plan = await retained_plan(backend.actor, run, task_id)
    await authorize(backend, run, task_id, receipt["task_request"], plan["frozen"])
    now = datetime.now(UTC)
    request = {
        "plan": plan,
        "run_id": run.run_id,
        "configuration_id": run.configuration_id,
        "task_request_sha256": digest(receipt["task_request"]),
        "intent_sha256": digest(intent(receipt)),
        "result_id": result_id,
        "artifact_id": artifact_id,
        "attempt_id": attempt_id,
    }
    job = ProductOperation(
        tenant_id=run.tenant_id,
        id=identifier(run.tenant_id, task_id),
        actor_id=backend.actor.user_id,
        product_id=product_id,
        project_id=project_id,
        operation=OPERATION,
        key_hash=digest([run.tenant_id, task_id]),
        request_hash=digest(request),
        request=request,
        state="queued",
        expires_at=now + timedelta(seconds=AUTHORIZATION_SECONDS),
        receipt={},
        created_at=now,
        updated_at=now,
    )
    backend.db.add(job)
    await backend.db.flush()
    receipt["publication_phase"] = status(job)
    if old:
        receipt["continuation_history"] = [*receipt.get("continuation_history", []), continuation_status(stopped)]
    receipt["continuation"] = await enqueue(backend, run, result_id, artifact_id, receipt, attempt_id=attempt_id, publication_operation_id=job.id)
    row.receipt, row.updated_at = receipt, now
    await backend.db.commit()
    return public_receipt(receipt)


async def advance(backend, continuation, run, receipt):
    """One phase attempt; never retries a claimed or unknown provider mutation."""
    from src.agentauth.task_publication_diagnostics import failure_diagnostic
    from src.agentauth.task_publication_visibility import observe_stopped_publication
    from src.agentauth.task_repository_publication import task_publication_branch

    task_id, request = receipt["task_id"], receipt["task_request"]
    job = await read_job(backend.db, backend.actor, run, task_id, request, lock=True)
    if job is None or continuation.request.get("publication_operation_id") != job.id or job.request["intent_sha256"] != digest(intent(receipt)):
        raise refused("remediation_publication_changed")
    if continuation.request.get("publication_ref_recovery_operation_id"):
        from src.l5_security_publication_ref_recovery import advance as recover

        return await recover(backend, continuation, run, receipt, job)
    if job.state == "confirmed":
        return None
    if job.state != "queued":
        # Even an abandoned claim may have sent. No later lease can replay it.
        if job.state == "running":
            job.state, job.updated_at = "unknown", datetime.now(UTC)
            job.receipt = {**(job.receipt or {}), "reason_code": "remediation_publication_outcome_unknown"}
            await backend.db.commit()
        return "blocked", "waiting_publication", (job.receipt or {}).get("reason_code", "remediation_publication_outcome_unknown")
    plan = job.request["plan"]
    await authorize(backend, run, task_id, request, plan["frozen"])
    if aware(job.expires_at) <= datetime.now(UTC):
        raise refused("remediation_publication_expired")
    if await retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
        raise refused("remediation_publication_evidence_changed")

    async def preflight():
        await authorize(backend, run, task_id, request, plan["frozen"])

    # Fresh absence is a prerequisite, never proof that the old effect did not
    # happen. Its original historical audit and unknown journal remain intact.
    await observe_stopped_publication(db=backend.db, tenant=run.tenant_id, task_id=task_id, frozen=plan["frozen"], reauthorize=preflight)
    if await retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
        raise refused("remediation_publication_evidence_changed")
    await fence(backend.db)
    job = await read_job(backend.db, backend.actor, run, task_id, request, lock=True)
    if job.state != "queued":
        raise refused("remediation_publication_changed")
    controller_owner = continuation.lease_owner
    phase_key, request_hash = (job.tenant_id, job.id), job.request_hash
    job.state, job.lease_owner, job.lease_until = "running", controller_owner, continuation.lease_until
    claim = {"attempted": True, "operation_id": job.id, "branch": task_publication_branch(task_id, job.id), "plan_sha256": payload_digest(plan)}
    job.receipt = claim
    job.updated_at = datetime.now(UTC)
    await backend.db.commit()  # The only send claim commits before provider IO.

    async def reauthorize():
        await authorize(backend, run, task_id, request, plan["frozen"])
        current = await read_job(backend.db, backend.actor, run, task_id, request, lock=True)
        now = datetime.now(UTC)
        if (
            current.state != "running"
            or current.lease_owner != controller_owner
            or current.lease_until is None
            or aware(current.lease_until) <= now
            or aware(current.expires_at) <= now
        ):
            raise refused("remediation_publication_lease_changed")

    try:
        completion = await core.publish(db=backend.db, tenant=run.tenant_id, operation_id=job.id, plan=plan, reauthorize=reauthorize)
        if await retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
            raise refused("remediation_publication_evidence_changed")
        await reauthorize()
    except Exception as error:
        await backend.db.rollback()
        # Rollback expires ORM instances, including the controller and run. Use
        # the captured identity to retain an unknown outcome without lazy IO or
        # fresh owner authority; this is evidence recording, never another send.
        job = await backend.db.get(ProductOperation, phase_key, with_for_update=True, populate_existing=True)
        if (
            job is not None
            and job.operation == OPERATION
            and job.request_hash == request_hash
            and digest(job.request) == request_hash
            and job.state == "running"
            and job.lease_owner == controller_owner
        ):
            job.state, job.updated_at = "unknown", datetime.now(UTC)
            job.receipt = {**claim, "reason_code": "remediation_publication_outcome_unknown", "diagnostic": failure_diagnostic(error)}
            await backend.db.commit()
        return "blocked", "waiting_publication", "remediation_publication_outcome_unknown"
    job = await read_job(backend.db, backend.actor, run, task_id, request, lock=True)
    job.state, job.completed_at, job.updated_at = "confirmed", datetime.now(UTC), datetime.now(UTC)
    job.receipt = {**claim, "completion": completion}
    await backend.db.commit()
    # Downstream scan/merge is a separate bounded tick under its native gates.
    return "waiting", "waiting_validation", None


async def observation(actor, run, task_id, request, *, db, with_repository=False, lock_sources=True):
    """Original Task evidence first, then a distinct service-verified phase proof."""
    from src.l5_integration import GatewayConfigurationBackend
    from src.l5_security_publication_amendment import observe_completed
    from src.l5_security_remediation import task_observation

    completed = await observe_completed(GatewayConfigurationBackend(db, actor), run, task_id, request, lock_sources=lock_sources)
    if completed is not None:
        return (completed["observed"], completed["frozen"]) if with_repository else completed["observed"]

    original, frozen = await task_observation(actor, run, task_id, request, db=db, with_repository=True, lock_sources=lock_sources)
    if original.get("state") != "failed":
        return (original, frozen) if with_repository else original
    job = await read_job(db, actor, run, task_id, request)
    if job is None:
        return (original, frozen) if with_repository else original
    completion = (job.receipt or {}).get("completion") if job.state == "confirmed" else None
    if job.state != "confirmed":
        from src.l5_security_publication_ref_recovery import completion as recovered_completion

        completion = await recovered_completion(db, job)
    if completion is None:
        return (original, frozen) if with_repository else original
    backend = GatewayConfigurationBackend(db, actor)
    plan = job.request["plan"]
    if await retained_plan(actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
        raise refused("remediation_publication_evidence_changed")

    async def reauthorize():
        await authorize(backend, run, task_id, request, plan["frozen"], read_only=True, lock_sources=lock_sources)

    from src.l5_security_publication_amendment import observe as amendment_observation

    proof = await amendment_observation(
        backend,
        run,
        task_id,
        request,
        completion,
        plan,
        lock_sources=lock_sources,
    )
    if proof is None:
        proof = await core.observe(db=db, tenant=run.tenant_id, operation_id=job.id, plan=plan, receipt=completion, reauthorize=reauthorize)
    observed = {**original, **proof["observed"]}
    return (observed, proof["frozen"]) if with_repository else observed


async def completed_evidence(db, *, tenant_id, owner_id, run, receipt, result_id, artifact_id, attempt_id):
    """Bind saved candidate authority to its exact confirmed service operation.

    No provider IO occurs at native scope/admission boundaries. Their saved
    observation must exactly match the service-confirmed phase receipt, while
    the surrounding scope checks continue to fence owner/source/configuration.
    """
    observed = receipt.get("task_observation") or {}
    if observed.get("state") != "failed" or observed.get("publication_phase") != "completed":
        return False
    try:
        job = await read_job(db, SimpleNamespace(org_id=tenant_id, user_id=owner_id), run, receipt["task_id"], receipt["task_request"])
        if (
            job is None
            or job.request.get("intent_sha256") != digest(intent(receipt))
            or any(
                job.request.get(key) != value for key, value in (("result_id", result_id), ("artifact_id", artifact_id), ("attempt_id", attempt_id))
            )
            or (receipt.get("publication_phase") or {}).get("operation_id") != job.id
            or (job.receipt or {}).get("attempted") is not True
        ):
            return False
        completion = (job.receipt or {}).get("completion") if job.state == "confirmed" else None
        if job.state != "confirmed":
            from src.l5_security_publication_ref_recovery import completion as recovered_completion

            completion = await recovered_completion(db, job)
        if completion is None:
            return False
        plan = job.request["plan"]
        if plan.get("scope") != {"tenant": tenant_id, "canonical_principal": "human:" + owner_id} or (
            plan.get("product_id"),
            plan.get("project_id"),
        ) != (run.product_id, run.project_id):
            return False
        expected = core.completion_evidence(plan=plan, operation_id=job.id, receipt=completion)["observed"]
        return all(observed.get(key) == value for key, value in expected.items()) and receipt.get("publication") == expected["publication"]
    except (HTTPException, KeyError, TypeError, ValueError, TaskStoreError):
        return False
