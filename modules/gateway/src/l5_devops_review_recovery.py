"""Resume only observation of an existing, identically authorized custom review."""

from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException
from l5_services.devops.operational_reviews import canonical_digest
from l5_services.dispatcher import dispatch_work
from l5_services.models.devops_operational_review import DevopsOperationalReviewRun
from l5_services.models.work import Work
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.auth.l5_execution_scope import require_execution_scope
from src.l5_devops_operational_reviews import OperationalReviewService, aware, run_view
from src.products.l5_devops_recovery import require_actor
from src.shared.models.vault import CredentialServiceDelegation


def rejected(code, message, status=409):
    return HTTPException(status, detail={"code": code, "message": message})


async def reconcile_original_review(backend, store, selected, reason, key):
    """No new native work, renewed consent, budget, deadline or source selection.

    Older workers classified broker transport errors as revoked consent. An
    explicit owner reconcile can requeue their original observation only while
    its exact original authority and time/poll allocation are still valid.
    """
    require_actor(backend.actor)
    run = await store.owned(selected.run_id)
    request = {"run_id": run.run_id, "reason": reason}
    digest = canonical_digest(request)
    previous = await store.replay("review_observation", key, digest)
    if previous is not None:
        return previous
    if not callable(backend.publish) or backend.sessions is None:
        raise rejected("operational_review_worker_unavailable", "The original review collector is not available.", 503)
    service = OperationalReviewService(backend)
    admission = run.admission or {}
    config, version, binding, parent = await service.authority(run.product_id, run.project_id, run.binding_id, execute=True)
    original_parent = (parent.id, parent.revision)
    review = await service.selected(binding, admission.get("review_id"))
    row = await backend.db.get(DevopsOperationalReviewRun, (run.tenant_id, run.run_id), with_for_update=True, populate_existing=True)
    if (
        run.service_id != "devops"
        or run.origin != "adp_submitted"
        or run.input.get("capability") != "prevention"
        or admission.get("causal_origin") != "operational_review"
        or row is None
        or row.review_id != review.review_id
        or not row.native_trigger_id
        or run.state != "blocked"
        or row.state != "blocked"
        or (row.last_error or {}).get("code") != "delegation_denied"
        or row.result_id is not None
    ):
        raise rejected("review_observation_not_blocked", "Only the original blocked review observation can be reconciled.")
    if (
        (config.configuration_id, version.revision, version.hash)
        != (run.configuration_id, run.configuration_revision, admission.get("configuration_hash"))
        or admission.get("configuration_id") != run.configuration_id
        or admission.get("configuration_revision") != run.configuration_revision
        or admission.get("binding_id") != binding.binding_id
        or admission.get("binding_generation") != binding.generation
        or binding.generation != run.binding_generation
        or admission.get("scope") != binding.scope
        or run.scope != binding.scope
        or admission.get("actor_id") != backend.actor.user_id
        or admission.get("actor_type") != "human"
        or admission.get("connection_ref") != binding.connection_ref
        or admission.get("provider_identity") != binding.provider_identity
        or admission.get("native_space_ref") != binding.native_resource_ref
        or admission.get("native_asset_ref") != review.native_asset_ref
        or admission.get("definition_hash") != review.definition_hash
        or run.input.get("operational_review_id") != review.review_id
        or run.input.get("binding_id") != binding.binding_id
        or run.input.get("configuration_revision") != run.configuration_revision
        or run.input.get("sources") != []
        or aware(row.scheduled_at).isoformat() != admission.get("scheduled_at")
    ):
        raise rejected("review_observation_selection_changed", "The original review selection must remain unchanged.")
    native = None
    if row.native_task_id is not None and row.native_execution_id is not None:
        native = {
            "tenant_id": run.tenant_id,
            "project_id": run.project_id,
            "source_connection_id": admission["connection_ref"]["source_connection_id"],
            "record_type": "native_job",
            "record_id": row.native_execution_id,
            "record_revision": row.native_task_id,
        }
    if bool(row.native_task_id) != bool(row.native_execution_id) or run.native_job_ref != native:
        raise rejected("review_observation_selection_changed", "The original native task identity must remain unchanged.")
    child = await backend.db.get(CredentialServiceDelegation, admission.get("delegation_id"), populate_existing=True)
    now = datetime.now(UTC)
    if (
        child is None
        or child.revision != admission.get("delegation_version")
        or child.parent_delegation_id != parent.id
        or child.revoked_at is not None
        or aware(child.expires_at) <= now
        or child.created_by != backend.actor.user_id
        or child.service_id != parent.service_id
        or child.visibility != parent.visibility
        or child.operations != ["product:read", "credential:session"]
        or child.sources != [{**binding.connection_ref, "record_type": "credential"}]
        or child.capabilities != ["prevention"]
        or child.execution_scope != parent.execution_scope
        or (child.tenant_id, child.product_id, child.project_id, child.credential_id, child.binding_generation)
        != (run.tenant_id, run.product_id, run.project_id, binding.connection_ref["record_id"], binding.generation)
    ):
        raise rejected("delegation_denied", "The original review consent is no longer current.", 403)
    await require_execution_scope(backend.db, child, check_binding=True, binding_id=binding.binding_id, binding_generation=binding.generation)
    if aware(run.deadline_at) <= now:
        raise rejected("operational_review_observation_expired", "The original observation deadline has ended.", 410)
    work = (await backend.db.scalars(select(Work).where(Work.tenant_id == run.tenant_id, Work.run_id == run.run_id).with_for_update())).all()
    if not work or any(
        item.kind != "operational_review"
        or item.generation != 1
        or item.completed_at is None
        or item.lease_until is not None
        and aware(item.lease_until) > now
        for item in work
    ):
        raise rejected("work_pending", "The existing review work must settle before observation can resume.")
    next_step = max(item.step for item in work) + 1
    max_polls = (admission.get("limits") or {}).get("max_polls")
    if type(max_polls) is not int or not 1 <= max_polls <= 60 or next_step >= max_polls:
        raise rejected("operational_review_poll_limit", "The original review observation allocation is exhausted.")
    adapter = await service.adapter(binding, parent, run.run_id, write=False)
    if await run_in_threadpool(adapter.asset, review) != review.native_asset_ref:
        raise rejected("review_observation_selection_changed", "The original native review definition changed.")
    await run_in_threadpool(adapter.trigger, review, row, row.native_trigger_id)
    # Recheck after the Get-only provider proof, before queuing any observation.
    require_actor(backend.actor)
    _, current_version, _, current_parent = await service.authority(run.product_id, run.project_id, run.binding_id, execute=True)
    await backend.db.refresh(child)
    if (
        (current_parent.id, current_parent.revision) != original_parent
        or current_version.hash != admission["configuration_hash"]
        or child.revoked_at is not None
        or child.revision != admission["delegation_version"]
        or aware(child.expires_at) <= datetime.now(UTC)
    ):
        raise rejected("delegation_denied", "Original authority changed during observation reconciliation.", 403)
    await require_execution_scope(backend.db, child, check_binding=True, binding_id=binding.binding_id, binding_generation=binding.generation)
    now = datetime.now(UTC)
    if aware(run.deadline_at) <= now:
        raise rejected("operational_review_observation_expired", "The original observation deadline has ended.", 410)
    work_id = str(uuid4())
    previous_error = row.last_error
    row.state, row.last_error, run.state = "scheduled", None, "submitted"
    run.next_check_at = now
    run.revision += 1
    run.monitoring = {
        **(run.monitoring or {}),
        "operational_review": run_view(row),
        "operational_review_recovery": {"work_id": work_id, "resumed_at": now.isoformat(), "previous_error": previous_error, "reason": reason},
    }
    backend.db.add(
        Work(tenant_id=run.tenant_id, work_id=work_id, run_id=run.run_id, kind="operational_review", generation=1, step=next_step, due_at=now)
    )
    result = await store._commit_mutation("review_observation", key, request, digest, run)
    # Durable SQL work remains repairable if immediate transport is unavailable.
    try:
        await dispatch_work(backend.sessions, run.tenant_id, work_id, backend.publish, now=now, service_id="devops")
    except Exception:
        pass
    return result
