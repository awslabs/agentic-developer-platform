"""Durable continuation of an explicitly handed-off repair; no Task creation.

ProductOperation is the same lease journal used by repository capture. Each
replica can recover a tick, while scan and merge journals retain their original
effect identities. A retained authorization subject is not a login credential.
"""

import asyncio
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import HTTPException
from l5_services.continuum_attempts import resolve_row
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, case, or_, select, update

from src.l5_continuation_context import OPERATION, SCHEMA, ContinuationScope, aware, context, digest, fence, intent, refused
from src.products.models import ProductOperation

LOGGER = logging.getLogger(__name__)
TICK_SECONDS = 60
LEASE_SECONDS = 90
AUTHORIZATION_SECONDS = 86400


class ContinuationSubject(BaseModel):
    """The authenticated handoff's subject, without tokens or admin authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    user_id: str
    org_id: str
    team_id: str
    account_type: Literal["human"] = "human"
    auth_source: Literal["jwt"] = "jwt"
    token_use: Literal["access"] = "access"
    scope: Literal[""] = ""
    agent_registry_id: Literal[""] = ""
    is_admin: Literal[False] = False
    cognito_username: Literal[""] = ""
    credential_scopes: list[str] = []


def status(job):
    saved = job.receipt or {}
    stopped = job.state not in {"queued", "running", "waiting", "unknown", "blocked", "complete"}
    return {
        "schema": SCHEMA,
        "mode": "server",
        "operation_id": job.id,
        "state": "blocked" if stopped else job.state,
        "stage": saved.get("stage", "waiting_task"),
        "reason_code": "remediation_continuation_stopped" if stopped else saved.get("reason_code"),
        "updated_at": aware(job.updated_at).isoformat(),
        "expires_at": aware(job.expires_at).isoformat(),
        "retry_at": aware(job.retry_at).isoformat() if job.retry_at and not stopped else None,
    }


async def enqueue(
    backend,
    run,
    result_id,
    artifact_id,
    receipt,
    *,
    attempt_id=None,
    publication_operation_id=None,
    publication_ref_recovery_operation_id=None,
    publication_amendment_operation_id=None,
):
    """Runs under the exact repair row lock, in the Task handoff transaction."""
    from src.auth.l5_owner_delegation import _owner
    from src.products.models import Product, Project

    if receipt.get("publication_phase") and publication_operation_id is None:
        return (await decorate(backend, run, result_id, artifact_id, receipt, attempt_id=attempt_id))["continuation"]
    if publication_operation_id is not None and (receipt.get("publication_phase") or {}).get("operation_id") != publication_operation_id:
        raise refused()
    if publication_ref_recovery_operation_id is not None and (
        publication_operation_id is None
        or (receipt.get("publication_ref_recovery") or {}).get("operation_id") != publication_ref_recovery_operation_id
    ):
        raise refused()
    if publication_amendment_operation_id is not None and (
        (receipt.get("publication_amendment") or {}).get("operation_id") != publication_amendment_operation_id
        or (receipt.get("publication_amendment") or {}).get("state") != "confirmed"
    ):
        raise refused()
    actor = backend.actor
    if (
        actor.account_type != "human"
        or actor.auth_source != "jwt"
        or actor.token_use != "access"
        or actor.org_id != run.tenant_id
        or actor.user_id != run.admission["scope"].get("owner_id")
        or not receipt.get("task_id")
        or type(receipt.get("auto_rescan")) is not bool
        or receipt.get("delivery_mode") not in {"pull_request", "auto_merge"}
    ):
        raise HTTPException(404, detail={"code": "not_found"})
    configuration, _ = await _owner(backend, run.product_id, run.project_id, "security")
    if configuration.configuration_id != run.configuration_id:
        raise refused()
    subject = ContinuationSubject(user_id=actor.user_id, org_id=actor.org_id, team_id=actor.team_id)
    # Match the worker and Product archive: remediation root, Product, Project,
    # then operation. Ordinary owner authorization above is still required.
    for model, identifier in ((Product, run.product_id), (Project, run.project_id)):
        if await backend.db.get(model, (run.tenant_id, identifier), with_for_update=True, populate_existing=True) is None:
            raise refused()
    request = {
        "schema": SCHEMA,
        "result_id": result_id,
        "artifact_id": artifact_id,
        "attempt_id": attempt_id,
        "run_id": run.run_id,
        "configuration_id": run.configuration_id,
        "product_id": run.product_id,
        "project_id": run.project_id,
        "subject": subject.model_dump(),
        "intent_sha256": digest(intent(receipt)),
    }
    key = [run.tenant_id, result_id, artifact_id, attempt_id, receipt["task_id"]]
    if publication_operation_id is not None:
        request["publication_operation_id"] = publication_operation_id
        key.append(publication_operation_id)
    if publication_ref_recovery_operation_id is not None:
        request["publication_ref_recovery_operation_id"] = publication_ref_recovery_operation_id
        key.append(publication_ref_recovery_operation_id)
    if publication_amendment_operation_id is not None:
        request["publication_amendment_operation_id"] = publication_amendment_operation_id
        key.append(publication_amendment_operation_id)
    key_hash = digest(key)
    identifier = str(uuid5(NAMESPACE_URL, OPERATION + ":" + key_hash))
    job = await backend.db.get(ProductOperation, (run.tenant_id, identifier), with_for_update=True, populate_existing=True)
    if job is None:
        now = datetime.now(UTC)
        job = ProductOperation(
            tenant_id=run.tenant_id,
            id=identifier,
            actor_id=actor.user_id,
            product_id=run.product_id,
            project_id=run.project_id,
            operation=OPERATION,
            key_hash=key_hash,
            request_hash=digest(request),
            request=request,
            state="queued",
            expires_at=now + timedelta(seconds=AUTHORIZATION_SECONDS),
            receipt={"stage": "waiting_publication" if publication_operation_id else "waiting_task"},
            created_at=now,
            updated_at=now,
        )
        backend.db.add(job)
        await backend.db.flush()
    if (
        job.operation != OPERATION
        or job.request_hash != digest(request)
        or job.request != request
        or (job.actor_id, job.product_id, job.project_id) != (actor.user_id, run.product_id, run.project_id)
    ):
        raise refused()
    # Repeated handoff does not renew the deadline or rearm a stopped workflow.
    return status(job)


async def decorate(backend, run, result_id, artifact_id, receipt, *, attempt_id=None, lock_sources=True):
    pointer = receipt.get("continuation")
    if pointer is None:
        from src.l5_security_publication import decorate as phase_status

        return await phase_status(backend, run, receipt, lock_sources=lock_sources)
    if not isinstance(pointer, dict) or pointer.get("schema") != SCHEMA or pointer.get("mode") != "server":
        raise refused()
    job = await backend.db.get(ProductOperation, (run.tenant_id, pointer.get("operation_id")), populate_existing=True)
    if (
        job is None
        or job.operation != OPERATION
        or job.actor_id != backend.actor.user_id
        or (job.product_id, job.project_id) != (run.product_id, run.project_id)
        or job.request_hash != digest(job.request)
        or any(
            job.request.get(k) != v
            for k, v in {
                "result_id": result_id,
                "artifact_id": artifact_id,
                "attempt_id": attempt_id,
                "run_id": run.run_id,
                "configuration_id": run.configuration_id,
                "product_id": run.product_id,
                "project_id": run.project_id,
                "intent_sha256": digest(intent(receipt)),
            }.items()
        )
    ):
        raise refused()
    phase = (receipt.get("publication_phase") or {}).get("operation_id")
    if job.request.get("publication_operation_id") != phase:
        raise refused()
    if job.request.get("publication_ref_recovery_operation_id") != (receipt.get("publication_ref_recovery") or {}).get("operation_id"):
        raise refused()
    if job.request.get("publication_amendment_operation_id") and job.request["publication_amendment_operation_id"] != (
        receipt.get("publication_amendment") or {}
    ).get("operation_id"):
        raise refused()
    from src.l5_security_publication import decorate as phase_status

    return await phase_status(backend, run, {**receipt, "continuation": status(job)}, lock_sources=lock_sources)


def available(now):
    return and_(
        ProductOperation.operation == OPERATION,
        or_(
            ProductOperation.state == "queued",
            and_(ProductOperation.state.in_(("waiting", "unknown")), ProductOperation.retry_at <= now),
            and_(ProductOperation.state == "running", ProductOperation.lease_until <= now),
        ),
        or_(ProductOperation.retry_at.is_(None), ProductOperation.retry_at <= now),
    )


async def claim(sessions, *, now=None):
    from src.l5_queue_registry import publisher

    # Probe/chat deployments share the application and database, but do not
    # install L5 transports. They must never take a lease they cannot execute.
    if publisher("security") is None:
        return None
    now = now or datetime.now(UTC)
    async with sessions() as db:
        candidate = await db.scalar(select(ProductOperation).where(available(now)).order_by(ProductOperation.updated_at).limit(1))
        if candidate is None:
            return None
        owner = str(uuid4())
        changed = await db.execute(
            update(ProductOperation)
            .where(ProductOperation.tenant_id == candidate.tenant_id, ProductOperation.id == candidate.id, available(now))
            .values(
                state="running",
                lease_owner=owner,
                lease_until=case(
                    (ProductOperation.request["publication_operation_id"].as_string().is_not(None), now + timedelta(seconds=330)),
                    else_=now + timedelta(seconds=LEASE_SECONDS),
                ),
                callback_sequence=ProductOperation.callback_sequence + 1,
                updated_at=now,
            ),
            execution_options={"synchronize_session": False},
        )
        identity = candidate.tenant_id, candidate.id, owner
        await db.commit()
        return identity if changed.rowcount == 1 else None


async def finish(db, identity, *, state, stage, reason_code=None, transient=False):
    now = datetime.now(UTC)
    job = await db.get(ProductOperation, identity[:2], populate_existing=True)
    if job is None:
        return False
    if state in {"waiting", "unknown"} and aware(job.expires_at) <= now:
        # The driver may return just before its deadline. Do not leave an
        # expired job looking active without a retry, or infer no provider
        # effect from the deadline passing between observation and commit.
        state = "unknown" if state == "unknown" or await possible_effect(db, job) else "blocked"
        reason_code = "remediation_continuation_expired"
    failures = job.attempt_count + 1 if transient else 0
    exhausted = failures >= 10
    if exhausted and state in {"waiting", "unknown"}:
        # Repeated read failures cannot turn a possible provider effect into a
        # no-effect stop. Unknown work remains reconcilable with its old ID.
        state = "unknown" if state == "unknown" else "blocked"
        reason_code = "remediation_continuation_retry_limit"
    changed = await db.execute(
        update(ProductOperation)
        .where(
            ProductOperation.tenant_id == identity[0],
            ProductOperation.id == identity[1],
            ProductOperation.operation == OPERATION,
            ProductOperation.state == "running",
            ProductOperation.lease_owner == identity[2],
            ProductOperation.lease_until > now,
        )
        .values(
            state=state,
            receipt={"stage": stage, **({"reason_code": reason_code} if reason_code else {})},
            attempt_count=min(failures, 10),
            lease_owner=None,
            lease_until=None,
            retry_at=now + timedelta(seconds=10 if transient else 15)
            if state in {"waiting", "unknown"} and not exhausted and aware(job.expires_at) > now
            else None,
            completed_at=now if state == "complete" else None,
            updated_at=now,
        ),
        execution_options={"synchronize_session": False},
    )
    await db.commit()
    return changed.rowcount == 1


async def possible_effect(db, job):
    try:
        _, row, _ = await resolve_row(
            db,
            (job.tenant_id, job.request["result_id"], job.request["artifact_id"]),
            job.actor_id,
            attempt_id=job.request.get("attempt_id"),
            write=True,
        )
        phase = row.receipt.get("publication_phase")
        if phase:
            from src.l5_security_publication import OPERATION as PUBLICATION_OPERATION

            publication = await db.get(ProductOperation, (job.tenant_id, phase.get("operation_id")), populate_existing=True)
            if publication is None or publication.operation != PUBLICATION_OPERATION or (publication.receipt or {}).get("attempted"):
                return True
        return bool(
            (row.receipt.get("merge_workflow") or {}).get("attempted")
            or (row.receipt.get("rescan_workflow") or {}).get("run_input")
            or row.receipt.get("candidate_run_id")
        )
    except Exception:
        return True


async def _row(backend, request):
    return (
        await resolve_row(
            backend.db,
            (backend.actor.org_id, request["result_id"], request["artifact_id"]),
            backend.actor.user_id,
            attempt_id=request.get("attempt_id"),
            write=True,
        )
    )[1]


async def advance(backend, job):
    """One bounded tick; native unknowns always use the retained operation."""
    from l5_services.security_remediation import inspect

    from src.l5_security_remediation_merge import start as merge
    from src.l5_security_remediation_rescan import start as rescan

    request = job.request
    args = (job.product_id, job.project_id, request["result_id"], request["artifact_id"])
    selector = {"attempt_id": request.get("attempt_id")}
    await fence(backend.db, read_only=True)
    saved = deepcopy((await _row(backend, request)).receipt)
    amendment = saved.get("publication_amendment")
    if amendment and amendment.get("state") != "confirmed" and not (saved.get("merge_workflow") or {}).get("attempted"):
        # A claimed append may already have moved the PR to D. Do not inspect
        # H's provider head until that append is reconciled. Existing H scans
        # keep their identity and active controller; no replacement is admitted.
        if saved.get("auto_rescan") is True and saved.get("state") != "verified_in_revision":
            return "waiting", "waiting_scan", "remediation_amendment_pending"
        return "blocked", "waiting_merge", "remediation_amendment_pending"
    if request.get("publication_operation_id"):
        from l5_services.security_remediation import selection

        from src.l5_security_publication import advance as publish

        store = await backend.result_store(job.product_id, job.project_id, "security")
        _, original, _ = await selection(store, request["result_id"], request["artifact_id"])
        outcome = await publish(backend, job, original, saved)
        if outcome is not None:
            return outcome
    if (saved.get("merge_workflow") or {}).get("attempted"):
        # The merge adapter only observes the original PR after its one claim.
        receipt = await merge(backend, *args, **selector)
    else:
        store = await backend.result_store(job.product_id, job.project_id, "security")
        recovered = None
        workflow = saved.get("rescan_workflow") or {}
        if workflow.get("run_input") and not saved.get("candidate_run_id"):
            from src.l5_security_remediation_rescan import retained_run

            recovered = await retained_run(backend, job.product_id, job.project_id, saved["rescan_plan"], workflow["run_input"])
        receipt = await inspect(
            store,
            request["result_id"],
            request["artifact_id"],
            refresh=True,
            **({"candidate_run_id": recovered.run_id} if recovered else {}),
            **selector,
        )
        task = receipt.get("task_observation") or {}
        if task.get("state") in {"failed", "cancelled", "expired"} and not (
            task.get("publication_phase") == "completed" and task.get("phase_completion_receipt") and task.get("validated_commit")
        ):
            return "blocked", "waiting_task", (task.get("error") or {}).get("code", "remediation_task_stopped")
        if not task.get("validated_commit"):
            stage = "waiting_validation" if task.get("state") in {"completed", "validating", "publishing"} else "waiting_task"
            if aware(job.expires_at) <= datetime.now(UTC):
                return "blocked", stage, "remediation_continuation_expired"
            return "waiting", stage, None
        if receipt.get("auto_rescan") is True and receipt.get("state") != "verified_in_revision":
            if receipt.get("state") == "findings_remain":
                return "blocked", "waiting_scan", "remediation_findings_remain"
            if receipt.get("candidate_run_id"):
                run = await backend.get_run(job.product_id, job.project_id, "security", receipt["candidate_run_id"])
                if run.state == "outcome_unknown" or run.provider_state == "unknown":
                    return "unknown", "waiting_scan", "remediation_scan_outcome_unknown"
                if run.state in {"failed", "cancelled", "expired", "blocked", "partial"}:
                    from l5_services.continuum_admission import _reservation
                    from l5_services.models.attempt import WorkerAttempt

                    attempt = await backend.db.scalar(
                        select(WorkerAttempt).where(
                            WorkerAttempt.tenant_id == run.tenant_id, WorkerAttempt.run_id == run.run_id, WorkerAttempt.operation == "submit"
                        )
                    )
                    unknown = _reservation(run, attempt) == "unknown"
                    reason = "remediation_scan_outcome_unknown" if unknown else "remediation_scan_stopped"
                    return "unknown" if unknown else "blocked", "waiting_scan", reason
                if aware(job.expires_at) <= datetime.now(UTC):
                    return "unknown", "waiting_scan", "remediation_continuation_expired"
                return "waiting", "waiting_scan", None
            # A lost reply may have admitted a run. Existing start first resolves
            # its exact receipt; its effect fences prevent a replacement send.
            await fence(backend.db)
            receipt = await rescan(backend, *args, **selector)
            return "waiting", "waiting_scan", None
        if receipt.get("delivery_mode") != "auto_merge":
            ci = receipt.get("ci") or {}
            if ci.get("head_revision") != (receipt.get("publication") or {}).get("head_revision") or ci.get("state") not in {
                "passed",
                "pending",
                "blocked",
            }:
                return "blocked", "waiting_ci", "remediation_ci_unconfirmed"
            if ci["state"] == "passed":
                return "complete", "complete", None
            if aware(job.expires_at) <= datetime.now(UTC):
                return "blocked", "waiting_ci", "remediation_continuation_expired"
            # CI may be rerun by the repository owner. Keep observing this same
            # head within the existing deadline; do not retry any provider job,
            # repair Task, scan or publication. Failed CI remains visible.
            return "waiting", "waiting_ci", next(iter(ci.get("reason_codes") or []), None)
        amendment = receipt.get("publication_amendment")
        if amendment and amendment.get("state") != "confirmed":
            # Finish the retained H scan first. A prepared or uncertain append
            # pauses only pre-effect merge and confirmation creates a D job.
            return "blocked", "waiting_merge", "remediation_amendment_pending"
        await fence(backend.db)
        receipt = await merge(backend, *args, **selector)
    ci = receipt.get("ci") or {}
    if ci.get("state") in {"pending", "blocked"} and (receipt.get("merge") or {}).get("state") in {"waiting", "blocked"}:
        return ("waiting" if ci["state"] == "pending" else "blocked"), "waiting_ci", next(iter(ci.get("reason_codes") or []), None)
    merged = receipt.get("merge") or {}
    state = merged.get("state")
    if state == "merged":
        return "complete", "complete", None
    if state == "outcome_unknown":
        # Keep the attempted flag. A future tick observes; it never reissues.
        return "unknown", "waiting_merge", "remediation_merge_outcome_unknown"
    if state == "blocked":
        return "blocked", "waiting_merge", next(iter(merged.get("reason_codes") or ["remediation_merge_blocked"]))
    if aware(job.expires_at) <= datetime.now(UTC):
        unknown = bool(((await _row(backend, request)).receipt.get("merge_workflow") or {}).get("attempted"))
        return "unknown" if unknown else "blocked", "waiting_merge", "remediation_continuation_expired"
    return "waiting", "waiting_merge", None


async def run(sessions, identity, *, driver=advance, backend_factory=None):
    from src.l5_integration import GatewayConfigurationBackend
    from src.l5_queue_registry import publisher

    publish = publisher("security")
    if publish is None:
        # Configuration may disappear after claim. Preserve the current lease
        # for a qualified replica to recover; do not turn it into an owner stop.
        return
    stage = "waiting_task"
    try:
        async with sessions() as peek:
            selected = await peek.get(ProductOperation, identity[:2])
            tick_seconds = 300 if selected and selected.request.get("publication_operation_id") else TICK_SECONDS
        async with asyncio.timeout(tick_seconds):
            async with sessions() as db:
                job = await db.get(ProductOperation, identity[:2], populate_existing=True)
                if job is None or job.operation != OPERATION or job.request_hash != digest(job.request):
                    raise refused()
                subject = ContinuationSubject.model_validate(job.request["subject"])
                if (subject.org_id, subject.user_id) != (job.tenant_id, job.actor_id):
                    raise refused()
                scope = ContinuationScope(job.tenant_id, job.id, job.request_hash, aware(job.expires_at), lease_owner=identity[2])
                stage = (job.receipt or {}).get("stage", stage)
                backend = (backend_factory or GatewayConfigurationBackend)(db, subject, publish=publish)
                with context(scope):
                    await fence(db, read_only=True)
                    state, stage, reason = await driver(backend, job)
                    await finish(db, identity, state=state, stage=stage, reason_code=reason)
    except asyncio.CancelledError:
        # No lease clearing on interruption; a replica recovers the same journal.
        raise
    except Exception as error:
        code, transient = "remediation_continuation_unavailable", isinstance(error, TimeoutError | ConnectionError)
        if isinstance(error, HTTPException):
            code = error.detail.get("code", code) if isinstance(error.detail, dict) else code
            transient = error.status_code >= 500
        async with sessions() as db:
            job = await db.get(ProductOperation, identity[:2], populate_existing=True)
            if job is None or job.lease_owner != identity[2] or job.state != "running":
                return
            # Never infer provider no-effect from a controller exception/expiry.
            effect = await possible_effect(db, job)
            expired = aware(job.expires_at) <= datetime.now(UTC)
            if code == "source_capture_preparing" and not expired:
                state, stage, transient = "waiting", "waiting_scan", False
            elif effect:
                state = "unknown"
            else:
                state = "waiting" if transient and not expired else "blocked"
            await finish(db, identity, state=state, stage=stage, reason_code=code, transient=transient)
        LOGGER.warning("Continuum continuation deferred", extra={"code": code, "state": state})


async def maintain(sessions):
    while True:
        try:
            identity = await claim(sessions)
            if identity is not None:
                await run(sessions, identity)
                continue
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.warning("Continuum continuation recovery unavailable")
        await asyncio.sleep(5)
