"""Additive, once-only recovery of a definitively refused retained ref creation.

Neither the failed Task, its journals, the retained publication nor its stopped
controller is rewritten. Current absence does not erase earlier Git objects.
"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from src.l5_continuation_context import aware, digest, fence, intent, refused
from src.products.models import ProductOperation
from src.tasks.records import payload_digest

OPERATION = "recoverRetainedPublicationRef"
SCHEMA = "remediation-publication-ref-recovery/v1"


def identifier(tenant, publication_id):
    return str(uuid5(NAMESPACE_URL, OPERATION + ":" + digest([tenant, publication_id])))


def snapshot(job):
    """Bind every persisted field, including the old terminal receipt and lease."""
    values = {column.key: getattr(job, column.key) for column in ProductOperation.__table__.columns}
    return {key: aware(value).isoformat() if isinstance(value, datetime) else deepcopy(value) for key, value in values.items()}


def definitive_refusal(diagnostic):
    return (
        isinstance(diagnostic, dict)
        and diagnostic.get("stage") == "ref_create"
        and diagnostic.get("category") in {"refused", "workflows_permission_required"}
        and type(diagnostic.get("http_status")) is int
        and diagnostic["http_status"] == 403
    )


def eligible(source, now=None):
    from src.agentauth.task_repository_publication import task_publication_branch
    from src.l5_security_publication import OPERATION as PUBLICATION

    now = now or datetime.now(UTC)
    saved = source.receipt or {}
    return (
        source.operation == PUBLICATION
        and source.state == "unknown"
        and source.request_hash == digest(source.request)
        and saved.get("attempted") is True
        and saved.get("operation_id") == source.id
        and saved.get("plan_sha256") == payload_digest(source.request["plan"])
        and saved.get("branch") == task_publication_branch(source.request["plan"]["source_task_id"], source.id)
        and saved.get("reason_code") == "remediation_publication_outcome_unknown"
        and definitive_refusal(saved.get("diagnostic"))
        and bool(source.lease_owner)
        and source.lease_until is not None
        and aware(source.lease_until) <= now
    )


async def stopped_controller(db, source, controller_id, *, lock=False):
    from src.l5_continuation_context import OPERATION as CONTINUATION

    old = await db.get(ProductOperation, (source.tenant_id, controller_id), populate_existing=True, with_for_update=lock)
    if (
        old is None
        or old.operation != CONTINUATION
        or old.request_hash != digest(old.request)
        or (old.actor_id, old.product_id, old.project_id) != (source.actor_id, source.product_id, source.project_id)
        or old.request.get("publication_operation_id") != source.id
        or old.request.get("publication_ref_recovery_operation_id") is not None
        or old.request.get("intent_sha256") != source.request.get("intent_sha256")
        or any(old.request.get(k) != source.request.get(k) for k in ("run_id", "configuration_id", "result_id", "artifact_id", "attempt_id"))
        or old.state != "blocked"
        or (old.receipt or {}).get("stage") != "waiting_publication"
        or (old.receipt or {}).get("reason_code") != "remediation_publication_outcome_unknown"
        or old.lease_owner is not None
        or old.lease_until is not None
    ):
        raise refused("remediation_publication_ref_recovery_controller_changed")
    return old


async def read_job(db, source, *, lock=False):
    job = await db.get(ProductOperation, (source.tenant_id, identifier(source.tenant_id, source.id)), populate_existing=True, with_for_update=lock)
    if job is None:
        return None
    if (
        job.operation != OPERATION
        or job.request_hash != digest(job.request)
        or (job.actor_id, job.product_id, job.project_id) != (source.actor_id, source.product_id, source.project_id)
        or job.request.get("source") != snapshot(source)
        or job.request.get("publication_operation_id") != source.id
    ):
        raise refused("remediation_publication_ref_recovery_changed")
    old = await stopped_controller(db, source, job.request.get("controller", {}).get("id"), lock=lock)
    if job.request.get("controller") != snapshot(old):
        raise refused("remediation_publication_ref_recovery_controller_changed")
    return job


def status(job):
    from src.agentauth.task_publication_diagnostics import PublicationDiagnostic

    diagnostic = (job.receipt or {}).get("diagnostic")
    return {
        "schema": SCHEMA,
        "operation_id": job.id,
        "publication_operation_id": job.request["publication_operation_id"],
        "source_task_id": job.request["source"]["request"]["plan"]["source_task_id"],
        "state": job.state,
        "reason_code": (job.receipt or {}).get("reason_code"),
        "updated_at": aware(job.updated_at).isoformat(),
        "expires_at": aware(job.expires_at).isoformat(),
        "prior_git_objects": "may_exist",
        "task_resumed": False,
        "validation_reexecuted": False,
        **({"diagnostic": PublicationDiagnostic.model_validate(diagnostic).model_dump()} if diagnostic else {}),
    }


async def decorate(backend, run, receipt, source, *, lock_sources=True):
    from src import l5_security_publication as phase

    job = await read_job(backend.db, source)
    if job is not None:
        return {**receipt, "publication_ref_recovery_available": False, "publication_ref_recovery": status(job)}
    available = False
    if eligible(source) and not any(
        receipt.get(k) is not None for k in ("publication", "rescan_plan", "rescan_workflow", "candidate_run_id", "merge", "merge_workflow")
    ):
        try:
            await stopped_controller(backend.db, source, (receipt.get("continuation") or {}).get("operation_id"))
            plan = source.request["plan"]
            await phase.authorize(
                backend, run, receipt["task_id"], receipt["task_request"], plan["frozen"], read_only=True, lock_sources=lock_sources
            )
            available = await phase.retained_plan(backend.actor, run, receipt["task_id"], audit_snapshot=plan["audit_snapshot"]) == plan
        except Exception:
            available = False
    return {**receipt, "publication_ref_recovery_available": available}


async def absence(backend, run, task_id, plan, source_id, reauthorize):
    from src.agentauth.task_publication_visibility import observe_stopped_publication

    old = await observe_stopped_publication(db=backend.db, tenant=run.tenant_id, task_id=task_id, frozen=plan["frozen"], reauthorize=reauthorize)
    retained = await observe_stopped_publication(
        db=backend.db, tenant=run.tenant_id, task_id=task_id, frozen=plan["frozen"], reauthorize=reauthorize, publication_operation_id=source_id
    )
    return {"old_task": old, "retained_publication": retained}


async def start(backend, run, row, source, *, attempt_id=None):
    from l5_services.security_remediation import public_receipt

    from src import l5_security_publication as phase
    from src.l5_security_continuation import AUTHORIZATION_SECONDS, enqueue
    from src.l5_security_continuation import status as controller_status

    receipt = deepcopy(row.receipt)
    existing = await read_job(backend.db, source, lock=True)
    if existing is not None:
        return await decorate(backend, run, {**public_receipt(receipt), "publication_phase": phase.status(source)}, source)
    if not eligible(source) or source.request.get("intent_sha256") != digest(intent(receipt)):
        raise refused("remediation_publication_ref_recovery_unavailable")
    if any(receipt.get(k) is not None for k in ("publication", "rescan_plan", "rescan_workflow", "candidate_run_id", "merge", "merge_workflow")):
        raise refused("remediation_effect_reconciliation_required")
    old = await stopped_controller(backend.db, source, (receipt.get("continuation") or {}).get("operation_id"), lock=True)
    source_before, old_before = snapshot(source), snapshot(old)
    task_id, plan = receipt["task_id"], source.request["plan"]

    async def authorize():
        await phase.authorize(backend, run, task_id, receipt["task_request"], plan["frozen"])

    await authorize()
    if await phase.retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
        raise refused("remediation_publication_evidence_changed")
    visibility = await absence(backend, run, task_id, plan, source.id, authorize)
    await authorize()
    if await phase.retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
        raise refused("remediation_publication_evidence_changed")
    source = await phase.read_job(backend.db, backend.actor, run, task_id, receipt["task_request"], lock=True)
    old = await stopped_controller(backend.db, source, old.id, lock=True)
    if snapshot(source) != source_before or snapshot(old) != old_before or not eligible(source):
        raise refused("remediation_publication_ref_recovery_changed")
    now = datetime.now(UTC)
    request = {"publication_operation_id": source.id, "source": source_before, "controller": old_before, "visibility": visibility}
    job = ProductOperation(
        tenant_id=run.tenant_id,
        id=identifier(run.tenant_id, source.id),
        actor_id=backend.actor.user_id,
        product_id=run.product_id,
        project_id=run.project_id,
        operation=OPERATION,
        key_hash=digest([run.tenant_id, source.id]),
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
    receipt["publication_phase"] = phase.status(source)
    receipt["publication_ref_recovery"] = status(job)
    receipt["publication_ref_recovery_available"] = False
    receipt["continuation_history"] = [*receipt.get("continuation_history", []), controller_status(old)]
    receipt["continuation"] = await enqueue(
        backend,
        run,
        source.request["result_id"],
        source.request["artifact_id"],
        receipt,
        attempt_id=attempt_id,
        publication_operation_id=source.id,
        publication_ref_recovery_operation_id=job.id,
    )
    row.receipt, row.updated_at = receipt, now
    await backend.db.commit()
    return public_receipt(receipt)


async def advance(backend, controller, run, receipt, source):
    from src import l5_security_publication as phase
    from src.agentauth.task_publication_diagnostics import failure_diagnostic
    from src.agentauth.task_repository_publication import task_publication_branch

    job = await read_job(backend.db, source, lock=True)
    if job is None or controller.request.get("publication_ref_recovery_operation_id") != job.id:
        raise refused("remediation_publication_ref_recovery_changed")
    if job.state == "confirmed":
        return None
    reason = "remediation_publication_ref_recovery_outcome_unknown"
    if job.state != "queued":
        if job.state == "running":
            job.state, job.updated_at = "unknown", datetime.now(UTC)
            job.receipt = {**(job.receipt or {}), "reason_code": reason, "outcome": "ambiguous"}
            await backend.db.commit()
        return "blocked", "waiting_publication", reason
    task_id, request, plan = receipt["task_id"], receipt["task_request"], source.request["plan"]
    if not eligible(source) or source.request.get("intent_sha256") != digest(intent(receipt)) or aware(job.expires_at) <= datetime.now(UTC):
        raise refused("remediation_publication_ref_recovery_expired")

    async def authorize():
        await phase.authorize(backend, run, task_id, request, plan["frozen"])

    await authorize()
    if await phase.retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
        raise refused("remediation_publication_evidence_changed")
    visibility = await absence(backend, run, task_id, plan, source.id, authorize)
    if await phase.retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
        raise refused("remediation_publication_evidence_changed")
    await fence(backend.db)
    source = await phase.read_job(backend.db, backend.actor, run, task_id, request, lock=True)
    job = await read_job(backend.db, source, lock=True)
    if job.state != "queued" or not eligible(source) or aware(job.expires_at) <= datetime.now(UTC):
        raise refused("remediation_publication_ref_recovery_changed")
    owner, key, request_hash, original_id = controller.lease_owner, (job.tenant_id, job.id), job.request_hash, source.id
    claim = {
        "attempted": True,
        "operation_id": job.id,
        "publication_operation_id": source.id,
        "branch": task_publication_branch(task_id, source.id),
        "plan_sha256": payload_digest(plan),
        "prior_git_objects": "may_exist",
        "original_ref_outcome": "definitively_refused",
        "visibility": visibility,
    }
    job.state, job.lease_owner, job.lease_until = "running", owner, controller.lease_until
    job.receipt, job.updated_at = claim, datetime.now(UTC)
    await backend.db.commit()

    async def reauthorize():
        await authorize()
        original = await phase.read_job(backend.db, backend.actor, run, task_id, request, lock=True)
        current = await read_job(backend.db, original, lock=True)
        now = datetime.now(UTC)
        if (
            current is None
            or current.state != "running"
            or current.lease_owner != owner
            or current.lease_until is None
            or aware(current.lease_until) <= now
            or aware(current.expires_at) <= now
        ):
            raise refused("remediation_publication_ref_recovery_lease_changed")

    async def pre_ref():
        await reauthorize()
        if await phase.retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
            raise refused("remediation_publication_evidence_changed")
        await absence(backend, run, task_id, plan, original_id, reauthorize)
        if await phase.retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
            raise refused("remediation_publication_evidence_changed")
        await reauthorize()

    try:
        completion = await phase.core.recover(
            db=backend.db, tenant=key[0], operation_id=original_id, recovery_operation_id=key[1], plan=plan, reauthorize=reauthorize, pre_ref=pre_ref
        )
        if await phase.retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) != plan:
            raise refused("remediation_publication_evidence_changed")
        await reauthorize()
    except Exception as error:
        await backend.db.rollback()
        job = await backend.db.get(ProductOperation, key, with_for_update=True, populate_existing=True)
        if (
            job is not None
            and job.operation == OPERATION
            and job.request_hash == request_hash
            and digest(job.request) == request_hash
            and job.state == "running"
            and job.lease_owner == owner
        ):
            diagnostic = failure_diagnostic(error)
            job.state, job.updated_at = "unknown", datetime.now(UTC)
            job.receipt = {
                **claim,
                "reason_code": reason,
                "diagnostic": diagnostic,
                "outcome": "ref_definitively_refused" if definitive_refusal(diagnostic) else "ambiguous",
            }
            await backend.db.commit()
        return "blocked", "waiting_publication", reason
    source = await phase.read_job(backend.db, backend.actor, run, task_id, request, lock=True)
    job = await read_job(backend.db, source, lock=True)
    job.state, job.completed_at, job.updated_at = "confirmed", datetime.now(UTC), datetime.now(UTC)
    job.receipt = {**claim, "completion": completion, "outcome": "confirmed"}
    await backend.db.commit()
    return "waiting", "waiting_validation", None


async def completion(db, source):
    """Resolve only verified additive evidence while binding the original rows."""
    job = await read_job(db, source)
    if job is None or job.state != "confirmed" or (job.receipt or {}).get("attempted") is not True:
        return None
    saved = job.receipt.get("completion")
    if (
        not isinstance(saved, dict)
        or saved.get("publication", {}).get("ref_recovery_operation_id") != job.id
        or job.receipt.get("publication_operation_id") != source.id
        or job.receipt.get("plan_sha256") != payload_digest(source.request["plan"])
        or job.receipt.get("outcome") != "confirmed"
        or job.receipt.get("prior_git_objects") != "may_exist"
        or job.receipt.get("original_ref_outcome") != "definitively_refused"
    ):
        raise refused("remediation_publication_ref_recovery_changed")
    return saved
