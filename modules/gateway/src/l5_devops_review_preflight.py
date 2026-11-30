"""A new review admission may observe settled predecessors, never resume them."""

from datetime import UTC, timedelta
from types import SimpleNamespace

from botocore.exceptions import ClientError
from fastapi import HTTPException
from l5_services.adapters.devops.operational_reviews import ReviewContractError
from l5_services.devops.operational_reviews import canonical_digest, scheduled_expression
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.devops_operational_review import DevopsOperationalReview, DevopsOperationalReviewRun
from l5_services.models.run import Run
from l5_services.models.work import Work
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.shared.models.vault import CredentialServiceDelegation, UserCredential

MAX_PREDECESSORS = 100
MAX_WORK = 60


def aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def blocked(message="Reconcile the existing invocation before scheduling another."):
    return HTTPException(409, detail={"code": "operational_review_already_active", "message": message})


def authority_selection(config, version, binding, grant, review):
    """Copy pins before ORM refreshes; authority itself is always checked live."""
    return {
        "product_id": config.product_id,
        "project_id": config.project_id,
        "tenant_id": config.tenant_id,
        "configuration_id": config.configuration_id,
        "binding_id": binding.binding_id,
        "credential_id": binding.connection_ref["record_id"],
        "grant_id": grant.id,
        "review_id": review.review_id,
        "digest": canonical_digest(
            {
                "configuration": [config.configuration_id, version.revision, version.hash, version.settings, config.owner_id],
                "binding": [
                    binding.binding_id,
                    binding.revision,
                    binding.generation,
                    binding.scope,
                    binding.connection_ref,
                    binding.native_resource_ref,
                    binding.provider_identity,
                ],
                "grant": [grant.id, grant.revision, aware(grant.expires_at).isoformat(), grant.execution_scope],
                "review": [review.review_id, review.state, review.definition_hash, review.definition, review.prompt, review.native_asset_ref],
            }
        ),
    }


async def recheck_authority(service, expected, scheduled, deadline, *, lock=False):
    if lock:
        # The intent is already durable. Fence configuration/consent changes
        # through this final authority check and the single native submission.
        # These locks do not authorize any old run or change its rows.
        for model, key in (
            (Configuration, (expected["tenant_id"], expected["configuration_id"])),
            (Binding, (expected["tenant_id"], expected["binding_id"])),
            (UserCredential, expected["credential_id"]),
            (CredentialServiceDelegation, expected["grant_id"]),
            (DevopsOperationalReview, (expected["tenant_id"], expected["review_id"])),
        ):
            if await service.db.get(model, key, with_for_update=True, populate_existing=True) is None:
                raise blocked("The current review authority changed before submission.")
    current = await service.authority(expected["product_id"], expected["project_id"], expected["binding_id"], execute=True)
    config, version, binding, grant = current
    review = await service.selected(binding, expected["review_id"])
    if authority_selection(*current, review) != expected:
        raise blocked("The current review authority changed during preflight. Refresh the selection.")
    try:
        scheduled_expression(scheduled, service.clock())
        if deadline >= aware(grant.expires_at):
            raise ValueError("Current consent no longer covers the scheduled observation window.")
    except ValueError as exc:
        raise HTTPException(422, detail={"code": "operational_review_schedule_invalid", "message": str(exc)}) from None
    return config, version, binding, grant, review


async def predecessor_proofs(service, binding, review, adapter):
    """Called under the existing native-budget admission mutex.

    Inspect the complete bounded blocker inventory. Lock Run before its review
    row and Work, matching worker/reconciliation order. No old row is written.
    """
    db, now = service.db, service.clock()
    candidates = (
        await db.scalars(
            select(DevopsOperationalReviewRun.run_id)
            .where(
                DevopsOperationalReviewRun.tenant_id == binding.tenant_id,
                DevopsOperationalReviewRun.review_id == review.review_id,
                DevopsOperationalReviewRun.state.not_in(("completed", "failed", "stopped")),
            )
            .order_by(DevopsOperationalReviewRun.run_id)
            .limit(MAX_PREDECESSORS + 1)
        )
    ).all()
    if len(candidates) > MAX_PREDECESSORS:
        raise blocked("The prior review inventory exceeds the bounded admission preflight.")
    proofs = []
    for run_id in candidates:
        run = await db.get(Run, (binding.tenant_id, run_id), with_for_update=True, populate_existing=True)
        row = await db.get(DevopsOperationalReviewRun, (binding.tenant_id, run_id), with_for_update=True, populate_existing=True)
        if run is None or row is None:
            raise blocked()
        admission = run.admission or {}
        native = {
            "tenant_id": binding.tenant_id,
            "project_id": binding.project_id,
            "source_connection_id": binding.connection_ref["source_connection_id"],
            "record_type": "native_job",
            "record_id": row.native_execution_id,
            "record_revision": row.native_task_id,
        }
        if (
            (run.state, row.state) not in {("blocked", "blocked"), ("expired", "observation_expired")}
            or aware(run.deadline_at) > now
            or aware(run.deadline_at) != aware(row.scheduled_at) + timedelta(minutes=75)
            or run.next_check_at is not None
            or row.result_id is not None
            or run.service_id != "devops"
            or run.origin != "adp_submitted"
            or run.trigger_id != "operational-review:" + review.review_id
            or (run.product_id, run.project_id, run.configuration_id, run.binding_id, run.binding_generation)
            != (binding.product_id, binding.project_id, binding.configuration_id, binding.binding_id, binding.generation)
            or row.review_id != review.review_id
            or admission.get("causal_origin") != "operational_review"
            or admission.get("service_id") != "devops"
            or admission.get("review_id") != review.review_id
            or admission.get("configuration_id") != run.configuration_id
            or admission.get("configuration_revision") != run.configuration_revision
            or admission.get("binding_id") != binding.binding_id
            or admission.get("binding_generation") != binding.generation
            or admission.get("actor_id") != service.backend.actor.user_id
            or admission.get("actor_type") != "human"
            or admission.get("scope") != binding.scope
            or run.scope != binding.scope
            or admission.get("connection_ref") != binding.connection_ref
            or admission.get("provider_identity") != binding.provider_identity
            or admission.get("native_space_ref") != binding.native_resource_ref
            or admission.get("native_asset_ref") != review.native_asset_ref
            or admission.get("definition_hash") != review.definition_hash
            or admission.get("scheduled_at") != aware(row.scheduled_at).isoformat()
            or run.input
            != {
                "service_id": "devops",
                "configuration_revision": run.configuration_revision,
                "binding_id": binding.binding_id,
                "capability": "prevention",
                "operational_review_id": review.review_id,
                "sources": [],
            }
            or run.native_job_ref != native
            or not all(isinstance(value, str) and value for value in (row.native_trigger_id, row.native_task_id, row.native_execution_id))
        ):
            raise blocked()
        version = await db.get(ConfigurationVersion, (run.tenant_id, run.configuration_id, run.configuration_revision))
        if version is None or version.hash != admission.get("configuration_hash"):
            raise blocked("The prior review's admitted configuration cannot be verified.")
        work = (
            await db.scalars(
                select(Work)
                .where(
                    Work.tenant_id == run.tenant_id,
                    Work.run_id == run.run_id,
                )
                .order_by(Work.work_id)
                .limit(MAX_WORK + 1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
        max_polls = (admission.get("limits") or {}).get("max_polls")
        if (
            type(max_polls) is not int
            or not 1 <= max_polls <= MAX_WORK
            or not 1 <= len(work) <= max_polls
            or any(
                item.kind != "operational_review"
                or item.generation != 1
                or not 0 <= item.step < max_polls
                or item.completed_at is None
                or item.completed_at is not None
                and aware(item.completed_at) > now
                or item.lease_owner is not None
                or item.lease_until is not None
                or item.dispatch_owner is not None
                or item.dispatch_until is not None
                for item in work
            )
        ):
            raise blocked("The prior review still has unsettled or unbounded observation work.")
        try:
            # Pass an immutable-value snapshot, not the mutable ORM row, into
            # the provider thread. SQL timestamps represent UTC on both stores.
            prior = SimpleNamespace(
                run_id=row.run_id,
                scheduled_at=aware(row.scheduled_at),
                native_trigger_id=row.native_trigger_id,
                native_task_id=row.native_task_id,
                native_execution_id=row.native_execution_id,
            )
            proof = await run_in_threadpool(adapter.observe_retired_invocation, review, prior)
        except ClientError as exc:
            # Retain actionable provider diagnostics without its raw response,
            # request body, credentials or potentially sensitive error prose.
            rejection = blocked("AWS rejected the prior review's read-only admission preflight.")
            rejection.detail["provider_error"] = {
                "code": str((exc.response.get("Error") or {}).get("Code", "provider_error"))[:128],
                "operation": str(exc.operation_name)[:128],
                "request_id": str((exc.response.get("ResponseMetadata") or {}).get("RequestId", ""))[:256],
            }
            raise rejection from exc
        except ReviewContractError as exc:
            rejection = blocked("The prior review's native identity, terminal state or schedule did not match.")
            rejection.detail["reason_code"] = "operational_review_predecessor_contract_mismatch"
            raise rejection from exc
        except Exception as exc:
            raise blocked("The prior review's exact native task and schedule could not be verified as retired.") from exc
        proofs.append(
            {
                "run_id": run.run_id,
                "run_revision": run.revision,
                "state": run.state,
                "review_state": row.state,
                "deadline_at": aware(run.deadline_at).isoformat(),
                "native_job_ref": native,
                "native_trigger_id": row.native_trigger_id,
                "native_asset_ref": review.native_asset_ref,
                "definition_hash": review.definition_hash,
                "settled_work_ids": [item.work_id for item in work],
                **proof,
            }
        )
    return proofs
