"""Fenced background readback of one admitted custom SRE invocation.

Only the Gateway schedules native work. This worker can observe and retire the
exact owned trigger; it has no CreateAsset/CreateTrigger/CreateBacklogTask path.
The existing SQL dispatcher transports these rows independently of the browser.
"""

import asyncio
from datetime import UTC, timedelta
from uuid import uuid4

from botocore.exceptions import ClientError
from sqlalchemy import select

from l5_services.adapters.devops.operational_reviews import OperationalReviewAdapter
from l5_services.devops.operational_review_results import store_result
from l5_services.devops.operational_reviews import delivery_window_end
from l5_services.devops.results import TERMINAL_STATUS
from l5_services.models.devops_operational_review import DevopsOperationalReview, DevopsOperationalReviewRun
from l5_services.models.evidence import ProviderObservation
from l5_services.models.run import Run
from l5_services.models.work import Work
from l5_services.work_store import claim_work

WORK_KIND = "operational_review"


def aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def run_view(row):
    return {"run_id": row.run_id, "review_id": row.review_id, "state": row.state,
            "scheduled_at": aware(row.scheduled_at).isoformat(), "native_trigger_id": row.native_trigger_id,
            "native_task_id": row.native_task_id, "native_execution_id": row.native_execution_id,
            "cleanup_state": row.cleanup_state, "result_id": row.result_id, "last_error": row.last_error,
            "max_cost": row.request["max_cost"]}


def provider_failure(exception):
    if isinstance(exception, ClientError):
        details = exception.response.get("Error") or {}
        return {"code": details.get("Code", "provider_error"), "operation": exception.operation_name,
                "message": details.get("Message", "AWS rejected the operation")[:2000]}
    return {"code": "operational_review_readback_unverified", "message": str(exception)[:2000]}


async def reconcile(db, run, review, row, adapter, *, now, work_id):
    """No create replay, replacement task, or successful state before collection."""
    if await asyncio.to_thread(adapter.asset, review) != review.native_asset_ref:
        raise ValueError("the native review definition changed after admission")
    if row.native_trigger_id is None:
        row.native_trigger_id = await asyncio.to_thread(adapter.reconcile_trigger, review, row)
        if row.native_trigger_id is None:
            row.last_error = {"code": "native_trigger_outcome_unknown",
                              "message": "No exact native trigger was found; creation has not been replayed."}
            return False
        row.cleanup_state = "pending"
    observed = await asyncio.to_thread(adapter.task, review, row)
    if observed is None:
        row.state = "scheduled"
        row.last_error = None
        run.monitoring = {**(run.monitoring or {}), "operational_review_delivery": {
            "scheduled_at": aware(row.scheduled_at).isoformat(),
            "delivery_window_ends_at": delivery_window_end(row.scheduled_at).isoformat(),
            "maximum_flexible_window_seconds": 1800}}
        if now >= delivery_window_end(row.scheduled_at):
            row.last_error = {"code": "native_task_linkage_unverified",
                              "message": "AWS's scheduling window ended, but the exact native task linkage is not verified. "
                                         "Observation continues within the original allowance; no native work was restarted."}
        # Missing linkage is not evidence that delivery failed or that a task
        # is absent. Never cancel it merely because observation is late.
        return False
    task = observed.native
    row.native_task_id, row.native_execution_id = task["taskId"], observed.execution_id
    native = {"tenant_id": run.tenant_id, "project_id": run.project_id,
              "source_connection_id": run.admission["connection_ref"]["source_connection_id"],
              "record_type": "native_job", "record_id": observed.execution_id, "record_revision": task["taskId"]}
    if run.native_job_ref not in (None, native):
        raise ValueError("native custom review identity changed")
    run.native_job_ref = native
    if row.cleanup_state not in {"paused", "schedule_exhausted"}:
        retirement = await asyncio.to_thread(adapter.retire_trigger, review, row, observed)
        row.cleanup_state = retirement["state"]
        run.monitoring = {**(run.monitoring or {}), "operational_review_retirement": retirement}
    outcome = TERMINAL_STATUS.get(task.get("status"))
    row.last_error = None
    if outcome and row.cleanup_state not in {"paused", "schedule_exhausted"}:
        # A task may finish before the flexible delivery window closes. Keep
        # its exact native outcome and observe retirement without UpdateTrigger
        # or successful publication, under the unchanged deadline/poll limit.
        row.state, run.state, run.provider_state = "collecting", "collecting", outcome
        return False
    if outcome == "completed":
        row.state, run.state, run.provider_state = "collecting", "collecting", "completed"
        collected = await asyncio.to_thread(adapter.collect, review, row, observed)
        # The collector rechecks native state after reading the report. Keep
        # SQL status and monitoring aligned with that final retained proof.
        retirement = collected["trigger_retirement"]
        if retirement.get("state") not in {"paused", "schedule_exhausted"}:
            raise ValueError("native trigger retirement was not verified during collection")
        row.cleanup_state = retirement["state"]
        run.monitoring = {**(run.monitoring or {}), "operational_review_retirement": retirement}
        row.result_id = await store_result(db, run, review, collected, now)
        row.state, run.state = "completed", "succeeded"
    elif outcome:
        row.state, run.state, run.provider_state = outcome, "cancelled" if outcome == "stopped" else outcome, outcome
    else:
        row.state, run.state, run.provider_state = "running", "running", "running"
    if outcome:
        db.add(ProviderObservation(tenant_id=run.tenant_id, observation_id=str(uuid4()), run_id=run.run_id,
            work_id=work_id, observed_at=now, payload={"native_job_ref": native, "status": task["status"],
                "outcome": outcome, "observed_at": now.isoformat()}))
    return bool(outcome)


async def execute_operational_review(service, envelope, *, adapter_factory=OperationalReviewAdapter):
    from l5_services.dispatcher import dispatch_work
    from l5_services.workers.execution import AuthorityRevoked

    if not isinstance(envelope, dict) or envelope.get("schema_version") != "1.0":
        return False
    claim = await claim_work(service.sessions, envelope.get("work_id"), envelope.get("generation"),
                             now=service.clock(), lease_seconds=300, service_id="devops")
    if claim is None:
        return False
    next_id = None
    async with service.sessions() as db:
        run = await db.get(Run, (claim.tenant_id, claim.run_id), with_for_update=True)
        row = await db.get(DevopsOperationalReviewRun, (claim.tenant_id, claim.run_id), with_for_update=True)
        review = await db.get(DevopsOperationalReview, (claim.tenant_id, row.review_id)) if row else None
        if (run is None or row is None or review is None or run.revision != claim.run_revision
                or claim.kind != WORK_KIND or run.service_id != "devops" or run.input.get("capability") != "prevention"
                or run.admission.get("causal_origin") != "operational_review"
                or run.admission.get("review_id") != review.review_id
                or run.admission.get("native_asset_ref") != review.native_asset_ref
                or run.admission.get("definition_hash") != review.definition_hash
                or (review.binding_id, review.binding_generation) != (run.binding_id, run.binding_generation)):
            return False
        now = service.clock()
        terminal = row.state in {"completed", "failed", "stopped"} and row.cleanup_state in {"paused", "schedule_exhausted"}
        poll_limit = (run.admission.get("limits") or {}).get("max_polls")
        if aware(run.deadline_at) <= now:
            row.state, run.state = "observation_expired", "expired"
            row.last_error = {"code": "operational_review_observation_expired",
                              "message": "The authorized observation window ended. No native work was restarted."}
            terminal = True
        elif type(poll_limit) is not int or not 1 <= poll_limit <= 60:
            row.state, run.state = "blocked", "blocked"
            row.last_error = {"code": "operational_review_limit_unverified",
                              "message": "The original observation allowance is unavailable. No native work was restarted."}
            terminal = True
        elif claim.step >= poll_limit:
            row.state, run.state = "observation_expired", "expired"
            row.last_error = {"code": "operational_review_poll_limit",
                              "message": "The original observation allowance ended. No native work was restarted."}
            terminal = True
        elif not terminal:
            try:
                provider = await service._authorize(run, claim, "operational_review")
                identity = run.admission["provider_identity"]
                space_arn = f"arn:aws:aidevops:{identity['region']}:{identity['account_id']}:agentspace/{review.native_space_id}"
                adapter = adapter_factory(provider.client("devops-agent"), review.native_space_id,
                                          space_arn=space_arn, clock=service.clock)
                terminal = await reconcile(db, run, review, row, adapter, now=now, work_id=claim.work_id)
            except AuthorityRevoked:
                row.state, run.state = "blocked", "blocked"
                row.last_error = {"code": "delegation_denied", "message": "Current owner consent or the selected binding no longer permits readback."}
                terminal = True
            except Exception as exc:
                row.last_error = provider_failure(exc)
                # Provider completion is retained while collection retries;
                # Results are successful only after the report is durable.
        work = await db.scalar(select(Work).where(Work.tenant_id == claim.tenant_id,
            Work.work_id == claim.work_id).execution_options(populate_existing=True).with_for_update())
        now = service.clock()
        if (work is None or work.fence != claim.fence or work.lease_owner != claim.owner
                or work.completed_at is not None or work.blocked_at is not None or work.lease_until is None
                or aware(work.lease_until) <= now):
            await db.rollback()
            return False
        work.completed_at, work.lease_owner, work.lease_until = now, None, None
        if not terminal:
            next_id = str(uuid4())
            due = min(now + timedelta(seconds=60), aware(run.deadline_at))
            db.add(Work(tenant_id=run.tenant_id, work_id=next_id, run_id=run.run_id, kind=WORK_KIND,
                        generation=claim.generation, step=claim.step + 1, due_at=due))
            run.next_check_at = due
        else:
            run.next_check_at = None
        run.monitoring = {**(run.monitoring or {}), "operational_review": run_view(row)}
        run.revision += 1
        await db.commit()
    if next_id is not None:
        await dispatch_work(service.sessions, claim.tenant_id, next_id, service.publish,
                            now=service.clock(), service_id="devops")
    return True
