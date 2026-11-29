"""One owner-authorized Task per completed automatic DevOps investigation.

The Product operation is a leased handoff journal, not another coding runtime.
Task admission owns execution, artifacts, spend, tools and publication. Losing
an acknowledgement reuses the recorded request and idempotency key.
"""

import asyncio
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import HTTPException
from l5_services.devops.findings import supported_finding
from l5_services.devops.mitigation import canonical
from l5_services.devops.remediation import board, evidence, task_request
from l5_services.models.configuration import ConfigurationVersion
from l5_services.models.evidence import AssessmentResult
from l5_services.models.finding import Finding
from l5_services.models.run import Run
from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from src.l5_continuation_context import aware, digest
from src.l5_security_continuation import ContinuationSubject
from src.l5_task_handoff import upload
from src.products.models import Product, ProductOperation, Project

LOGGER = logging.getLogger(__name__)
OPERATION = "remediateDevopsIncident"
ACTIVE = ("queued", "running", "waiting")
LEASE_SECONDS = 180


def identifier(tenant, run_id):
    return str(uuid5(NAMESPACE_URL, f"{OPERATION}:{tenant}:{run_id}"))


def selection(settings):
    return (settings.get("devops") or {}).get("remediation") or {}


def eligible(run, settings):
    return (
        run.origin == "adp_submitted"
        and run.service_id == "devops"
        and run.state == "succeeded"
        and run.input.get("capability") == "investigation"
        and (run.admission or {}).get("event_kind") == "native_event"
        and settings.get("enabled") is True
        and (settings.get("devops") or {}).get("paused") is not True
        and selection(settings).get("enabled") is True
    )


def status(job):
    if job is None:
        return {"state": "not_requested"}
    saved = job.receipt or {}
    return {
        "state": job.state,
        "stage": saved.get("stage", "queued"),
        "operation_id": job.id,
        "updated_at": aware(job.updated_at).isoformat(),
        **{key: saved[key] for key in ("reason_code", "task_id", "publication", "ci", "merge", "recovery") if saved.get(key)},
        **(
            {
                "completion_reconciliation": {
                    "state": "verified",
                    "task_state": "failed",
                    "task_resumed": False,
                    "accepted_at": saved["completion_reconciliation"]["accepted_at"],
                }
            }
            if saved.get("completion_reconciliation")
            else {}
        ),
    }


async def read_status(backend, product_id, project_id, result_id):
    store = await backend.result_store(product_id, project_id, "devops", remediation_read_only=True)
    result = await store.get(result_id)
    run = store.runs[result["run_id"]]
    if (run.admission or {}).get("scope", {}).get("owner_id") != backend.actor.user_id:
        raise HTTPException(404, detail={"code": "not_found"})
    job = await backend.db.get(ProductOperation, (run.tenant_id, identifier(run.tenant_id, run.run_id)))
    return status(job)


async def discover(sessions):
    async with sessions() as db:
        rows = (
            await db.execute(
                select(Run, ConfigurationVersion, AssessmentResult)
                .join(
                    ConfigurationVersion,
                    and_(
                        ConfigurationVersion.tenant_id == Run.tenant_id,
                        ConfigurationVersion.configuration_id == Run.configuration_id,
                        ConfigurationVersion.revision == Run.configuration_revision,
                    ),
                )
                .join(AssessmentResult, and_(AssessmentResult.tenant_id == Run.tenant_id, AssessmentResult.run_id == Run.run_id))
                .where(
                    Run.service_id == "devops",
                    Run.state == "succeeded",
                    AssessmentResult.version == 1,
                    ConfigurationVersion.settings["devops"]["remediation"]["enabled"].as_boolean().is_(True),
                    ~exists(
                        select(ProductOperation.id).where(
                            ProductOperation.tenant_id == Run.tenant_id,
                            ProductOperation.operation == OPERATION,
                            ProductOperation.request["run_id"].as_string() == Run.run_id,
                        )
                    ),
                )
                .order_by(Run.deadline_at, Run.run_id)
                .limit(25)
            )
        ).all()
        for run, version, result in rows:
            product = await db.get(Product, (run.tenant_id, run.product_id))
            owner = (run.admission or {}).get("scope", {}).get("owner_id")
            admitted = bool(product and owner and eligible(run, version.settings))
            now = datetime.now(UTC)
            request = {
                "run_id": run.run_id,
                "result_id": result.result_id,
                "configuration_id": run.configuration_id,
                "configuration_revision": run.configuration_revision,
                "subject": ContinuationSubject(
                    user_id=owner or "", org_id=run.tenant_id, team_id=(product.team_id or "") if product else ""
                ).model_dump(),
            }
            db.add(
                ProductOperation(
                    tenant_id=run.tenant_id,
                    id=identifier(run.tenant_id, run.run_id),
                    actor_id=owner or "",
                    product_id=run.product_id,
                    project_id=run.project_id,
                    operation=OPERATION,
                    key_hash=digest(run.run_id),
                    request_hash=digest(request),
                    request=request,
                    state="queued" if admitted else "skipped",
                    receipt={"stage": "queued" if admitted else "ineligible_investigation"},
                    created_at=now,
                    updated_at=now,
                    expires_at=now + timedelta(hours=24),
                )
            )
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                return


def available(now):
    return and_(
        ProductOperation.operation == OPERATION,
        ProductOperation.state.in_(ACTIVE),
        or_(ProductOperation.retry_at.is_(None), ProductOperation.retry_at <= now),
        or_(ProductOperation.lease_until.is_(None), ProductOperation.lease_until <= now),
    )


async def claim(sessions):
    now = datetime.now(UTC)
    async with sessions() as db:
        job = await db.scalar(select(ProductOperation).where(available(now)).order_by(ProductOperation.updated_at).limit(1))
        if job is None:
            return None
        lease = str(uuid4())
        changed = await db.execute(
            update(ProductOperation)
            .where(ProductOperation.tenant_id == job.tenant_id, ProductOperation.id == job.id, available(now))
            .values(state="running", lease_owner=lease, lease_until=now + timedelta(seconds=LEASE_SECONDS), updated_at=now),
            execution_options={"synchronize_session": False},
        )
        identity = (job.tenant_id, job.id, lease)
        await db.commit()
        return identity if changed.rowcount == 1 else None


async def leased(backend, job):
    lease = job.lease_owner
    current = await backend.db.get(ProductOperation, (job.tenant_id, job.id), with_for_update=True, populate_existing=True)
    if (
        current is None
        or current.operation != OPERATION
        or current.request_hash != digest(current.request)
        or current.request_hash != job.request_hash
        or current.state != "running"
        or current.lease_owner != lease
        or current.lease_until is None
        or aware(current.lease_until) <= datetime.now(UTC)
    ):
        raise HTTPException(409, detail={"code": "devops_remediation_lease_lost"})
    return current


async def authority(backend, job, *, effects=False):
    # Lifecycle changes lock Product before cancelling operations. Use the same
    # lock order and hold these through each effect's final authority check.
    for model, identifier in ((Product, job.product_id), (Project, job.project_id)):
        if await backend.db.get(model, (job.tenant_id, identifier), with_for_update=True, populate_existing=True) is None:
            raise HTTPException(404, detail={"code": "not_found"})
    await leased(backend, job)
    return await scope_authority(backend, job, effects=effects)


async def scope_authority(backend, job, *, effects=False):
    """Current owner/configuration fences, also used before repairing a skipped handoff."""
    from src.auth.l5_owner_delegation import _owner
    from src.tasks.human_authority import require_current_owner

    await require_current_owner(backend.db, tenant=job.tenant_id, principal="human:" + job.actor_id)
    configuration, current = await _owner(backend, job.product_id, job.project_id, "devops")
    run = await backend.db.get(Run, (job.tenant_id, job.request["run_id"]))
    pinned = await backend.db.get(ConfigurationVersion, (job.tenant_id, job.request["configuration_id"], job.request["configuration_revision"]))
    if (
        run is None
        or pinned is None
        or not eligible(run, pinned.settings)
        or configuration.configuration_id != run.configuration_id
        or run.configuration_revision != pinned.revision
        or run.admission["scope"].get("owner_id") != job.actor_id
        or (run.product_id, run.project_id) != (job.product_id, job.project_id)
    ):
        raise HTTPException(409, detail={"code": "devops_remediation_scope_changed"})
    if effects:
        if aware(job.expires_at) <= datetime.now(UTC):
            raise HTTPException(409, detail={"code": "devops_remediation_expired"})
        versions = (
            await backend.db.scalars(
                select(ConfigurationVersion).where(
                    ConfigurationVersion.tenant_id == job.tenant_id,
                    ConfigurationVersion.configuration_id == run.configuration_id,
                    ConfigurationVersion.revision >= pinned.revision,
                    ConfigurationVersion.revision <= current.revision,
                )
            )
        ).all()
        if any(not eligible(run, version.settings) or selection(version.settings) != selection(pinned.settings) for version in versions):
            raise HTTPException(409, detail={"code": "devops_remediation_disabled_or_changed"})
    return run, pinned


async def repository(backend, run, selected, *, effects=False):
    from src.agentauth.task_repository_policy import repositories
    from src.agentauth.task_service_policy import TaskServicePolicyStore
    from src.l5_task_repository import source_repository

    expected = await source_repository(backend.db, backend.actor, run, selected["source_ref"], lock=effects)
    policy = await run_in_threadpool(TaskServicePolicyStore().get, tenant_id=run.tenant_id, canonical_principal_id="human:" + backend.actor.user_id)
    if (
        not policy
        or policy.get("status") != "active"
        or "agent-task-gpt-developer" not in policy.get("allowed_personas", [])
        or not {"submit", "read", "artifacts"} <= set(policy.get("task_scopes", []))
    ):
        raise HTTPException(409, detail={"code": "devops_remediation_task_not_enrolled"})
    binding = repositories(policy).get(selected["repository_alias"]) or {}
    if (
        any(binding.get(key) != value for key, value in expected.items())
        or not binding.get("remediation_defaults")
        or binding.get("continuum_branch_source")
        or binding.get("source_revision") != selected["source_ref"]["record_revision"]
        or (selected["delivery_mode"] == "auto_merge" and binding.get("remediation_auto_merge") is not True)
    ):
        raise HTTPException(409, detail={"code": "devops_remediation_repository_not_enrolled"})
    return {"alias": selected["repository_alias"], "binding": binding}, expected


async def advance(backend, job, *, admission=None, artifacts=None):
    from src.agentauth.task_admission_routes import SubmitRequest, get_admission
    from src.agentauth.task_repository_policy import repository_digest
    from src.tasks import http
    from src.tasks.authz import Caller
    from src.tasks.records import idempotency_partition, payload_digest

    http.require_flag(http.FLAG_READ)
    run, pinned = await authority(backend, job)
    selected = selection(pinned.settings)
    saved = dict(job.receipt or {})
    saved.pop("reason_code", None)
    if saved.get("task_id"):
        if aware(job.expires_at) <= datetime.now(UTC):
            return {**saved, "reason_code": "devops_remediation_observation_expired"}, "blocked"
        from src.l5_devops_delivery import observe

        return await observe(backend, job, run, selected, saved)
    if "task_request" not in saved:
        await authority(backend, job, effects=True)
        frozen, _ = await repository(backend, run, selected, effects=True)
        result = await backend.db.get(AssessmentResult, (job.tenant_id, job.request["result_id"]))
        findings = (await backend.db.scalars(select(Finding).where(Finding.tenant_id == job.tenant_id, Finding.result_id == result.result_id))).all()
        if not any(supported_finding(item.payload) for item in findings):
            return {**saved, "stage": "not_required", "reason_code": "no_confirmed_findings"}, "complete"
        defaults = frozen["binding"]["remediation_defaults"]
        document = evidence(
            run,
            result.result_id,
            result.payload,
            [{**item.payload, "finding_id": item.finding_id} for item in findings],
            defaults.get("review_constraints", []),
        )
        raw = canonical(document)
        await authority(backend, job, effects=True)
        evidence_id = await upload(job, "incident", raw, "application/json", artifacts=artifacts)
        definition = canonical(board(document, evidence_id, defaults["acceptance_criteria"]))
        await authority(backend, job, effects=True)
        board_id = await upload(job, "board", definition, "application/json", artifacts=artifacts)
        request = task_request(
            run, result.result_id, selected, repository_digest(frozen), evidence_id, raw, board_id, definition, defaults["acceptance_criteria"]
        )
        return {
            **saved,
            "stage": "admitting_task",
            "task_request": request,
            "idempotency_key": job.id,
            "evidence_parts": [{"content_sha256": sha256(raw).hexdigest(), "content_length": len(raw)}],
            "repository": frozen,
        }, "queued"
    service = admission or get_admission()
    caller = Caller("human:" + job.actor_id, job.tenant_id, frozenset({"adp-tasks/submit", "adp-tasks/artifacts"}))
    request = SubmitRequest.model_validate(saved["task_request"]).model_dump(exclude_unset=True)
    key = idempotency_partition(tenant=job.tenant_id, canonical_principal=caller.principal_id, idempotency_key=saved["idempotency_key"])
    accepted = await run_in_threadpool(service.repository._read_idempotency, key)
    if accepted:
        from src.tasks.prepared_intent import require_live_request

        require_live_request(accepted)
        if accepted["request_digest"] != payload_digest(request):
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
    else:
        await authority(backend, job, effects=True)
        frozen, _ = await repository(backend, run, selected, effects=True)
        if frozen != saved["repository"]:
            raise HTTPException(409, detail={"code": "devops_remediation_repository_changed"})
        http.require_flag("ADP_TASK_API_ADMISSION_ENABLED")
        accepted = await service.admit(caller=caller, submit=request, idempotency_key=saved["idempotency_key"], db=backend.db)
    return {**saved, "stage": "remediation", "task_id": accepted["task_id"]}, "waiting"


async def retain(db, identity, receipt, *, state, error=False):
    now = datetime.now(UTC)
    job = await db.get(ProductOperation, identity[:2], populate_existing=True)
    failures = min(10, job.attempt_count + 1) if job and error else 0
    if failures == 10:
        state = "blocked"
    changed = await db.execute(
        update(ProductOperation)
        .where(
            ProductOperation.tenant_id == identity[0],
            ProductOperation.id == identity[1],
            ProductOperation.lease_owner == identity[2],
            ProductOperation.state == "running",
            ProductOperation.lease_until > now,
        )
        .values(
            receipt=receipt,
            state=state,
            attempt_count=failures,
            updated_at=now,
            lease_owner=None,
            lease_until=None,
            retry_at=now + timedelta(seconds=30) if state == "waiting" else None,
        ),
        execution_options={"synchronize_session": False},
    )
    if changed.rowcount != 1:
        await db.rollback()
        raise HTTPException(409, detail={"code": "devops_remediation_lease_lost"})
    await db.commit()


async def run_job(sessions, identity, *, backend_factory=None, driver=advance):
    from src.l5_integration import GatewayConfigurationBackend
    from src.l5_queue_registry import publisher

    try:
        async with asyncio.timeout(120), sessions() as db:
            job = await db.get(ProductOperation, identity[:2], populate_existing=True)
            if job is None or job.state != "running" or job.lease_owner != identity[2] or aware(job.lease_until) <= datetime.now(UTC):
                return
            job = SimpleNamespace(
                **{
                    key: deepcopy(getattr(job, key))
                    for key in (
                        "tenant_id",
                        "id",
                        "actor_id",
                        "product_id",
                        "project_id",
                        "operation",
                        "request_hash",
                        "request",
                        "receipt",
                        "lease_owner",
                        "lease_until",
                        "created_at",
                        "expires_at",
                    )
                }
            )
            subject = ContinuationSubject.model_validate(job.request["subject"])
            if (subject.user_id, subject.org_id) != (job.actor_id, job.tenant_id):
                raise HTTPException(409, detail={"code": "devops_remediation_scope_changed"})
            backend = (backend_factory or GatewayConfigurationBackend)(db, subject, publish=publisher("devops"))
            receipt, state = await driver(backend, job)
            await retain(db, identity, receipt, state=state)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        code = getattr(error, "code", "devops_remediation_unavailable")
        http_status = getattr(error, "status_code", getattr(error, "status", 503))
        if isinstance(error, HTTPException) and isinstance(error.detail, dict):
            code = error.detail.get("code", code)
        if isinstance(error, ValueError):
            code, http_status = "devops_remediation_evidence_or_policy_invalid", 409
        async with sessions() as db:
            job = await db.get(ProductOperation, identity[:2], populate_existing=True)
            if job is None or job.lease_owner != identity[2]:
                return
            transient = http_status >= 500 and aware(job.expires_at) > datetime.now(UTC)
            await retain(db, identity, {**(job.receipt or {}), "reason_code": code}, state="waiting" if transient else "blocked", error=True)
        LOGGER.warning("DevOps Task handoff deferred", extra={"code": code})


async def maintain(sessions):
    from src.l5_queue_registry import publisher

    while True:
        try:
            if publisher("devops") is not None:
                await discover(sessions)
                for _ in range(10):
                    identity = await claim(sessions)
                    if identity is None:
                        break
                    await run_job(sessions, identity)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.warning("DevOps Task handoff discovery unavailable")
        await asyncio.sleep(10)
