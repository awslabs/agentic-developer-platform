"""Current owner authority for one exact upstream correction to an existing PR.

Original Task, publication, validation, scan and controller journals are retained.
Only this distinct Product operation may append; claimed outcomes are reconciled
without another append. Original H evidence never becomes a claimed D scan.
"""

import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import HTTPException
from l5_services.continuum_attempts import resolve_row
from l5_services.security_remediation import expected_exclusions, public_receipt, selection

from src.agentauth import task_repository_amendment as core
from src.l5_continuation_context import aware, digest, intent, refused
from src.products.models import ProductOperation
from src.tasks.records import payload_digest

OPERATION = "amendPublishedTaskChange"
SCHEMA = "remediation-publication-amendment/v1"
COMPLETED_BASIS = "task-completed-publication-basis/v1"


def identifier(tenant, task_id):
    return str(uuid5(NAMESPACE_URL, OPERATION + ":" + digest([tenant, task_id])))


def require(value, reason="remediation_amendment_changed"):
    if not value:
        raise refused(reason)


def status(job, receipt=None):
    plan = job.request["plan"]
    result = {
        "schema": SCHEMA,
        "operation_id": job.id,
        "state": job.state,
        "source_head_revision": plan["selection"]["expected_head"],
        "plan_sha256": payload_digest(plan),
        "upstream_commit": plan["selection"]["upstream_commit"],
        "paths": plan["selection"]["paths"],
        "correction_sha256": plan["correction_sha256"],
        "validation_inherited": True,
        "validation_reexecuted": False,
        "reason_code": (job.receipt or {}).get("reason_code"),
    }
    if job.state == "confirmed":
        result["head_revision"] = completion(job)["head_revision"]
    if receipt and receipt.get("fixed") is True and receipt.get("verified_revision") == result["source_head_revision"]:
        result["scan_revision"] = receipt["verified_revision"]
    return result


def completion(job):
    plan, saved = job.request["plan"], (job.receipt or {}).get("completion") or {}
    require(
        job.state == "confirmed"
        and job.receipt.get("attempted") is True
        and saved.get("plan_sha256") == payload_digest(plan)
        and isinstance(saved.get("head_revision"), str)
        and re.fullmatch(core.SHA, saved["head_revision"])
        and saved.get("parent_revision") == plan["selection"]["expected_head"]
        and saved.get("tree") == plan["expected_tree"]
        and saved.get("validation_projection_tree") == plan["validation_projection_tree"]
        and saved.get("scan_scope_tree") == plan["scan_scope_tree"]
        and saved.get("correction_sha256") == plan["correction_sha256"]
    )
    return saved


def evidence(job):
    """Bounded owner review packet; original bytes come only from trusted Git."""
    plan = deepcopy(job.request["plan"])
    result = {"schema": "remediation-publication-amendment-evidence/v1", "plan": plan, "plan_sha256": payload_digest(plan)}
    if job.state == "confirmed":
        proof = deepcopy(completion(job))
        result.update(completion=proof, completion_sha256=payload_digest(proof))
    return result


def amended_publication(job, original):
    result = completion(job)
    return {
        **original,
        "head_revision": result["head_revision"],
        "source_head_revision": result["parent_revision"],
        "validation_status": "inherited",
        "amendment_operation_id": job.id,
        "equivalence_receipt_sha256": payload_digest(result),
    }


async def read_job(db, actor, run, task_id, request, *, lock=False):
    job = await db.get(ProductOperation, (run.tenant_id, identifier(run.tenant_id, task_id)), populate_existing=True, with_for_update=lock)
    if job is not None:
        require(
            job.operation == OPERATION
            and job.actor_id == actor.user_id
            and (job.product_id, job.project_id) == (run.product_id, run.project_id)
            and job.request_hash == digest(job.request)
            and job.request.get("task_request_sha256") == digest(request)
            and job.request.get("run_id") == run.run_id
            and job.request.get("configuration_id") == run.configuration_id
        )
    return job


async def original_basis(backend, run, receipt, *, verify_inventory=True, lock_sources=True):
    from src import l5_security_publication as phase
    from src.l5_security_publication_ref_recovery import completion as recovered_completion

    task_id = receipt["task_id"]
    original = await phase.read_job(backend.db, backend.actor, run, task_id, receipt["task_request"])
    if original is None:
        from src.l5_security_remediation import completed_publication_basis

        require(not receipt.get("publication_phase"), "remediation_amendment_original_publication_required")
        return await completed_publication_basis(backend.actor, run, task_id, receipt["task_request"], db=backend.db, lock_sources=lock_sources)
    plan = original.request["plan"]
    saved = original.receipt.get("completion") if original.state == "confirmed" else await recovered_completion(backend.db, original)
    require(saved is not None, "remediation_amendment_original_publication_required")
    if verify_inventory:
        require(await phase.retained_plan(backend.actor, run, task_id, audit_snapshot=plan["audit_snapshot"]) == plan)
    proof = phase.core.completion_evidence(plan=plan, operation_id=original.id, receipt=saved)
    require((receipt.get("publication_phase") or {}).get("operation_id") == original.id)
    return plan, saved["publication"], proof


async def authorize_original(backend, run, receipt, original, *, read_only=False, lock_sources=True):
    from src import l5_security_publication as phase

    if original.get("schema") == COMPLETED_BASIS:
        # original_basis has just re-read exact native completion, source and
        # Task evidence. The provider checks the actual original/amended PR.
        await phase.authorize_owner(backend, run, receipt["task_request"], original["frozen"], read_only=read_only)
    else:
        await phase.authorize(
            backend, run, receipt["task_id"], receipt["task_request"], original["frozen"], read_only=read_only, lock_sources=lock_sources
        )


def no_merge_effect(receipt):
    require(
        not (receipt.get("merge_workflow") or {}).get("attempted")
        and (receipt.get("merge") or {}).get("state") not in {"merged", "queued", "outcome_unknown"},
        "remediation_amendment_merge_reconciliation_required",
    )


async def row_for(backend, run, request, *, lock=True):
    _, row, children = await resolve_row(
        backend.db,
        (run.tenant_id, request["result_id"], request["artifact_id"]),
        backend.actor.user_id,
        attempt_id=request.get("attempt_id"),
        write=lock,
    )
    require(not children or row is children[-1], "remediation_attempt_superseded")
    return row


async def authorize(backend, run, request, *, read_only=False, lock_sources=True, reseal=False):
    row = await row_for(backend, run, request, lock=not read_only)
    receipt = row.receipt
    require(digest(intent(receipt)) == request["intent_sha256"] and expected_exclusions(run, receipt) == request["plan"]["exclusions"])
    # Reseal the retained artifact inventory at admission, pre-claim and
    # confirmation. Every provider read still checks current owner/source/Task
    # authority and authenticated persisted evidence, without refetching the
    # whole historical validation inventory for each Git tree or blob.
    original, published, _ = await original_basis(backend, run, receipt, verify_inventory=reseal, lock_sources=lock_sources)
    require(payload_digest(original) == request["plan"]["original_plan_sha256"] and published == request["plan"]["original_publication"])
    await authorize_original(backend, run, receipt, original, read_only=read_only, lock_sources=lock_sources)
    if not read_only:
        no_merge_effect(receipt)
    return row, original


async def prepare(backend, product_id, project_id, result_id, artifact_id, body, *, attempt_id=None):
    try:
        selected = core.AmendmentSelection.model_validate(body).model_dump()
    except ValueError:
        raise HTTPException(422, detail={"code": "validation_error"}) from None
    store = await backend.result_store(product_id, project_id, "security")
    _, run, _ = await selection(store, result_id, artifact_id)
    locator = {"result_id": result_id, "artifact_id": artifact_id, "attempt_id": attempt_id}
    row = await row_for(backend, run, locator)
    receipt = deepcopy(row.receipt)
    require(bool(receipt.get("task_id")), "remediation_task_required")
    job = await read_job(backend.db, backend.actor, run, receipt["task_id"], receipt["task_request"], lock=True)
    if job is not None:
        require(job.request["plan"]["selection"] == selected)
        return await decorate(backend, run, public_receipt(receipt))
    no_merge_effect(receipt)
    original, publication, _ = await original_basis(backend, run, receipt)

    async def authority():
        if original.get("schema") == COMPLETED_BASIS:
            fresh, published, _ = await original_basis(backend, run, receipt, verify_inventory=False)
            require(fresh == original and published == publication)
        await authorize_original(backend, run, receipt, original)

    await authority()
    async with core.provider(
        db=backend.db, tenant=run.tenant_id, frozen=original["frozen"], publication=publication, reauthorize=authority
    ) as provider:
        plan = await provider.prepare(
            selection=selected, original_plan=original, publication=publication, exclusions=expected_exclusions(run, receipt)
        )
    request = {
        **locator,
        "run_id": run.run_id,
        "configuration_id": run.configuration_id,
        "task_request_sha256": digest(receipt["task_request"]),
        "intent_sha256": digest(intent(receipt)),
        "plan": plan,
    }
    row, _ = await authorize(backend, run, request, reseal=True)
    now = datetime.now(UTC)
    job = ProductOperation(
        tenant_id=run.tenant_id,
        id=identifier(run.tenant_id, receipt["task_id"]),
        actor_id=backend.actor.user_id,
        product_id=product_id,
        project_id=project_id,
        operation=OPERATION,
        key_hash=digest([run.tenant_id, receipt["task_id"]]),
        request_hash=digest(request),
        request=request,
        state="prepared",
        expires_at=now + timedelta(hours=24),
        receipt={},
        created_at=now,
        updated_at=now,
    )
    backend.db.add(job)
    row.receipt = {**row.receipt, "publication_amendment": status(job, row.receipt)}
    await backend.db.commit()
    return await decorate(backend, run, public_receipt(row.receipt))


async def continue_after_confirmation(backend, run, row, job):
    """A stopped pre-effect merge gets a distinct controller; active H scan stays."""
    from src import l5_security_continuation as continuation

    receipt = deepcopy(row.receipt)
    old = receipt.get("continuation") or {}
    if not old:
        return
    controller = await backend.db.get(ProductOperation, (run.tenant_id, old.get("operation_id")), populate_existing=True)
    require(controller is not None and controller.operation == continuation.OPERATION)
    if controller.state in {"queued", "running", "waiting", "unknown"}:
        return
    # No owner/security pause or unrelated failed execution is silently resumed.
    if not (
        controller.state == "blocked"
        and (controller.receipt or {}).get("stage") in {"waiting_merge", "waiting_ci"}
        and (controller.receipt or {}).get("reason_code") in {"required_check_failed", "remediation_amendment_pending"}
    ):
        return
    receipt["continuation_history"] = [*receipt.get("continuation_history", []), continuation.status(controller)]
    receipt["continuation"] = await continuation.enqueue(
        backend,
        run,
        job.request["result_id"],
        job.request["artifact_id"],
        receipt,
        attempt_id=job.request.get("attempt_id"),
        publication_operation_id=(receipt.get("publication_phase") or {}).get("operation_id"),
        publication_ref_recovery_operation_id=(receipt.get("publication_ref_recovery") or {}).get("operation_id"),
        publication_amendment_operation_id=job.id,
    )
    row.receipt = receipt


async def apply(backend, product_id, project_id, result_id, artifact_id, body, *, attempt_id=None):
    require(isinstance(body, dict) and set(body) == {"plan_sha256"}, "remediation_amendment_plan_required")
    store = await backend.result_store(product_id, project_id, "security")
    _, run, _ = await selection(store, result_id, artifact_id)
    # Async rollback expires ORM instances. Retain only this immutable locator
    # for recording/returning unknown evidence; it grants no provider authority.
    view_run = SimpleNamespace(**{key: getattr(run, key) for key in ("tenant_id", "run_id", "configuration_id", "product_id", "project_id")})
    locator = {"result_id": result_id, "artifact_id": artifact_id, "attempt_id": attempt_id}
    row = await row_for(backend, run, locator)
    task_id, task_request = row.receipt["task_id"], row.receipt["task_request"]
    job = await read_job(backend.db, backend.actor, run, task_id, task_request, lock=True)
    require(
        job is not None
        and body["plan_sha256"] == payload_digest(job.request["plan"])
        and all(job.request.get(key) == value for key, value in locator.items())
    )
    if job.state == "confirmed":
        await continue_after_confirmation(backend, run, row, job)
        await backend.db.commit()
        return await decorate(backend, run, public_receipt(row.receipt))
    request, plan = deepcopy(job.request), deepcopy(job.request["plan"])
    row, original = await authorize(backend, run, request)
    sending = job.state == "prepared"
    require(sending or job.state in {"unknown", "running"})
    now = datetime.now(UTC)
    if sending:
        require(aware(job.expires_at) > now, "remediation_amendment_expired")

        async def preflight():
            await authorize(backend, run, request)

        async with core.provider(
            db=backend.db, tenant=run.tenant_id, frozen=original["frozen"], publication=plan["original_publication"], reauthorize=preflight
        ) as provider:
            fresh = await provider.prepare(
                selection=plan["selection"], original_plan=original, publication=plan["original_publication"], exclusions=plan["exclusions"]
            )
        require(fresh == plan, "remediation_amendment_evidence_changed")
        row, _ = await authorize(backend, run, request, reseal=True)
        job = await read_job(backend.db, backend.actor, run, task_id, task_request, lock=True)
        require(job.state == "prepared")
        job.state, job.lease_owner, job.lease_until = "running", str(uuid4()), now + timedelta(minutes=10)
        job.receipt, job.updated_at = {"attempted": True}, now
        row.receipt = {**row.receipt, "publication_amendment": status(job, row.receipt)}
        await backend.db.commit()
    elif job.state == "running":
        require(job.lease_until is None or aware(job.lease_until) <= now, "remediation_amendment_in_progress")
    identity, lease = (job.tenant_id, job.id), job.lease_owner

    async def authority():
        await authorize(backend, run, request, read_only=not sending)
        current = await read_job(backend.db, backend.actor, run, task_id, task_request, lock=sending)
        require(current is not None and current.request == request and current.state in ({"running"} if sending else {"running", "unknown"}))
        if sending:
            require(
                current.lease_owner == lease
                and current.lease_until is not None
                and aware(current.lease_until) > datetime.now(UTC)
                and aware(current.expires_at) > datetime.now(UTC),
                "remediation_amendment_lease_changed",
            )

    try:
        async with core.provider(
            db=backend.db,
            tenant=run.tenant_id,
            frozen=original["frozen"],
            publication=plan["original_publication"],
            reauthorize=authority,
            write=sending,
        ) as provider:
            proof = await (provider.append(plan) if sending else provider.reconcile(plan))
        await authority()
        await authorize(backend, run, request, read_only=not sending, reseal=True)
        row = await row_for(backend, run, request)
        no_merge_effect(row.receipt)
        job = await backend.db.get(ProductOperation, identity, populate_existing=True, with_for_update=True)
        job.state, job.receipt, job.updated_at = "confirmed", {"attempted": True, "completion": proof}, datetime.now(UTC)
        receipt = deepcopy(row.receipt)
        if receipt.get("merge_workflow"):
            receipt["merge_history"] = [
                *receipt.get("merge_history", []),
                {"merge_workflow": receipt.pop("merge_workflow"), "merge": receipt.pop("merge", None)},
            ]
            receipt.pop("merge_verified", None)
        receipt["publication_amendment"] = status(job, receipt)
        receipt["amended_publication"] = amended_publication(job, receipt["publication"])
        row.receipt = receipt
        await continue_after_confirmation(backend, run, row, job)
        await backend.db.commit()
        return await decorate(backend, run, public_receipt(row.receipt))
    except Exception as error:
        await backend.db.rollback()
        job = await backend.db.get(ProductOperation, identity, populate_existing=True, with_for_update=True)
        if job is not None and job.state != "confirmed":
            job.state, job.updated_at = "unknown", datetime.now(UTC)
            job.receipt = {**(job.receipt or {}), "attempted": True, "reason_code": "remediation_amendment_outcome_unknown"}
            await backend.db.commit()
        if isinstance(error, HTTPException) and error.status_code in {401, 403, 404}:
            # Retain the possible effect while preserving the ordinary current
            # ownership boundary; a revoked caller receives no review packet.
            raise
        return await decorate(backend, view_run, public_receipt((await row_for(backend, view_run, request, lock=False)).receipt))


async def decorate(backend, run, receipt, *, lock_sources=True):
    if not receipt.get("task_id"):
        return receipt
    job = await read_job(backend.db, backend.actor, run, receipt["task_id"], receipt["task_request"])
    if job is None:
        return receipt
    result = {**receipt, "publication_amendment": status(job, receipt), "publication_amendment_evidence": evidence(job)}
    if job.state == "confirmed":
        result["amended_publication"] = amended_publication(job, receipt["publication"])
    return result


async def observe(backend, run, task_id, request, original_completion, original_plan, *, lock_sources=True):
    """Return original H completion plus separately verified current D evidence."""
    job = await read_job(backend.db, backend.actor, run, task_id, request)
    if job is None or job.state != "confirmed":
        return None
    from src.agentauth.task_publication_continuation import completion_evidence

    original_proof = completion_evidence(plan=original_plan, operation_id=original_completion["operation_id"], receipt=original_completion)
    return await observe_proof(backend, run, job, original_proof, original_plan, lock_sources=lock_sources)


async def observe_completed(backend, run, task_id, request, *, lock_sources=True):
    """Observe amended normal completion, preserving its original validation."""
    job = await read_job(backend.db, backend.actor, run, task_id, request)
    if job is None or job.state != "confirmed":
        return None
    row = await row_for(backend, run, job.request, lock=False)
    if row.receipt.get("publication_phase"):
        return None
    original, published, proof = await original_basis(backend, run, row.receipt, lock_sources=lock_sources)
    require(
        original.get("schema") == COMPLETED_BASIS
        and payload_digest(original) == job.request["plan"]["original_plan_sha256"]
        and published == job.request["plan"]["original_publication"]
    )
    return await observe_proof(backend, run, job, proof, original, lock_sources=lock_sources)


async def observe_proof(backend, run, job, original_proof, original_plan, *, lock_sources=True):
    result = completion(job)
    merged_commit = await native_merge_commit(backend, run, job, original_plan)

    async def authority():
        await authorize(backend, run, job.request, read_only=True, lock_sources=lock_sources)

    async with core.provider(
        db=backend.db,
        tenant=run.tenant_id,
        frozen=original_plan["frozen"],
        publication=job.request["plan"]["original_publication"],
        reauthorize=authority,
    ) as provider:
        require(await provider.verify(job.request["plan"], head=result["head_revision"], merged_commit=merged_commit) == result)
    observed = {
        **original_proof["observed"],
        "publication_amendment": status(job),
        "amended_publication": amended_publication(job, original_proof["observed"]["publication"]),
    }
    return {**original_proof, "observed": observed}


def merge_basis(job, receipt):
    return {
        "operation_id": job.id,
        "completion_sha256": payload_digest(completion(job)),
        "original_publication": receipt["publication"],
        "verified_revision": receipt.get("verified_revision"),
        "base_revision": job.request["plan"]["base_revision"],
    }


async def native_merge_commit(backend, run, job, original_plan):
    """Only a proven native D merge allows observing a closed amended PR."""
    receipt = (await row_for(backend, run, job.request, lock=False)).receipt
    workflow, merged = receipt.get("merge_workflow") or {}, receipt.get("merge") or {}
    if merged.get("state") != "merged":
        return None
    plan, sent = workflow.get("plan") or {}, workflow.get("evidence") or {}
    amended = amended_publication(job, receipt["publication"])
    require(
        workflow.get("attempted") is True
        and receipt.get("merge_verified") is True
        and plan.get("task_id") == receipt["task_id"]
        and plan.get("repository") == original_plan["frozen"]
        and plan.get("publication") == amended
        and plan.get("amendment") == merge_basis(job, receipt)
        and sent.get("head_revision") == merged.get("head_revision") == amended["head_revision"]
        and sent.get("base_revision") == job.request["plan"]["base_revision"]
        and isinstance(merged.get("merge_commit"), str)
        and re.fullmatch(core.SHA, merged["merge_commit"]),
        "remediation_amendment_native_merge_unconfirmed",
    )
    return merged["merge_commit"]


async def merge_publication(backend, run, receipt):
    """H scan remains H; only this authenticated equivalence may select D."""
    if not receipt.get("publication_amendment"):
        return receipt["publication"], None
    job = await read_job(backend.db, backend.actor, run, receipt["task_id"], receipt["task_request"])
    require(job is not None)
    require(job.state == "confirmed", "remediation_amendment_pending")
    await authorize(backend, run, job.request, read_only=True)
    amended = amended_publication(job, receipt["publication"])
    require(receipt.get("amended_publication") == amended and amended["source_head_revision"] == receipt["publication"]["head_revision"])
    return amended, merge_basis(job, receipt)


def fence_merge(receipt, plan):
    amendment = receipt.get("publication_amendment")
    if amendment is None:
        require(not plan.get("amendment"))
        return
    require(amendment.get("state") == "confirmed", "remediation_amendment_pending")
    require(
        plan.get("amendment", {}).get("operation_id") == amendment.get("operation_id")
        and plan.get("publication") == receipt.get("amended_publication"),
        "remediation_amendment_merge_changed",
    )
